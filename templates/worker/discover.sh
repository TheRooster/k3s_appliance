#!/bin/sh
# Default discovery script (design doc 5.1 step 3). Runs on a diskless Alpine worker.
# Reports this node to the admin inventory API, keeps a heartbeat going, and listens on a TCP
# port for the operator's reboot request. The report needs only busybox tools. In the background the node then installs
# sshd and the tools that prepare disks (partitions, filesystems, LVM, RAID). sshd runs only while the admin node
# holds at least one SSH public key, and only keys log in. The facts are read again on every heartbeat, so a disk
# that the operator changes over SSH shows up within one interval.
# @REBOOT_PORT@ and @HEARTBEAT_SECONDS@ are filled in when the installer publishes this file.
REBOOT_PORT=@REBOOT_PORT@
HEARTBEAT_SECONDS=@HEARTBEAT_SECONDS@

say() { echo "k8s-appliance discovery: $*" > /dev/console 2>/dev/null; echo "discovery: $*"; }

URL="$(sed -n 's/.*k8s_script=\([^ ]*\).*/\1/p' /proc/cmdline)"
BASE="${URL%/ipxe/*}"
[ -n "$BASE" ] || { say "no k8s_script on the kernel command line"; exit 1; }

# The interface that holds the default route is the primary one. Without a route, the first
# interface that is not loopback.
IFACE="$(ip -4 route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }')"
if [ -z "$IFACE" ]; then
  for n in /sys/class/net/*; do [ "${n##*/}" != lo ] && { IFACE="${n##*/}"; break; }; done
fi
MAC="$(cat "/sys/class/net/$IFACE/address")"
IP="$(ip -4 -o addr show dev "$IFACE" | awk '{ sub("/.*", "", $4); print $4; exit }')"

MEM="$(awk '/^MemTotal:/ { print $2 * 1024 }' /proc/meminfo)"
CORES="$(grep -c '^processor' /proc/cpuinfo)"
MHZ="$(awk -F: '/^cpu MHz/ { printf "%d", $2; exit }' /proc/cpuinfo)"
ARCH="$(uname -m)"

# Text from a kernel file as one safe token: letters, digits, dot, underscore and dash. A disk that has
# no such file leaves the field out, and then pre-config cannot name the disk by it.
token() { for f in "$@"; do [ -r "$f" ] && t="$(tr -c 'A-Za-z0-9._-' '_' < "$f" | sed 's/^_*//; s/_*$//')" && [ -n "$t" ] && { echo "$t"; return; }; done; }

# What blkid says about a device, as safe tokens: B_UUID and B_TYPE (a filesystem), B_PARTUUID (a partition), B_PTTYPE (a
# partition table). busybox blkid prints nothing for a blank device, and only PARTUUID for an empty partition. The
# leading space in each pattern keeps UUID from matching PARTUUID and TYPE from matching PTTYPE.
blk() {
  o="$(blkid "$1" 2>/dev/null)"
  B_UUID=""; B_TYPE=""; B_PARTUUID=""; B_PTTYPE=""
  for f in UUID TYPE PARTUUID PTTYPE; do
    # shellcheck disable=SC2034  # eval below reads v.
    v="$(echo "$o" | sed -n "s/.* $f=\"\([^\"]*\)\".*/\1/p" | head -n 1 | tr -d '\n' | tr -c 'A-Za-z0-9._-' '_')"
    eval "B_$f=\$v"
  done
}

# One entry of the disk list. Arguments: kind, name, sysfs directory, extra JSON fields. The entry holds the size, the
# filesystem (uuid, fstype), the partition table (ptable) and whether another device holds it (held, a PV or a RAID
# member). A device that holds a filesystem or has no partition table and no holder can take a mount.
entry() {
  E="{\"name\":\"$2\",\"kind\":\"$1\",\"size_bytes\":$(( $(cat "$3/size") * 512 ))"
  blk "/dev/$2"
  [ -n "$B_UUID" ] && E="$E,\"uuid\":\"$B_UUID\""
  [ -n "$B_TYPE" ] && E="$E,\"fstype\":\"$B_TYPE\""
  [ -n "$B_PARTUUID" ] && E="$E,\"partuuid\":\"$B_PARTUUID\""
  [ -n "$B_PTTYPE" ] && E="$E,\"ptable\":true"
  [ -n "$(ls "$3/holders" 2>/dev/null)" ] && E="$E,\"held\":true"
  echo "$E$4}"
}

# The disks, their partitions, the LVM volumes and the RAID arrays. A disk shows what survives a reboot (filesystem UUID,
# serial, WWN), a partition its PARTUUID, an LVM volume its device mapper name and a RAID array its UUID. Read on every
# heartbeat.
collect_disks() {
  DISKS=""
  add() { DISKS="$DISKS${DISKS:+,}$1"; }
  for d in /sys/block/*; do
    n="${d##*/}"
    case "$n" in loop*|ram*|zram*|nbd*|sr*|fd*) continue ;; esac
    [ -r "$d/size" ] || continue
    case "$n" in
      dm-*)
        # Only LVM volumes. Other device mapper devices (multipath, crypt) are not offered.
        case "$(cat "$d/dm/uuid" 2>/dev/null)" in LVM-*) ;; *) continue ;; esac
        lv="$(tr -d '\n' < "$d/dm/name" | tr -c 'A-Za-z0-9._-' '_')"
        [ "$(cat "$d/size")" -gt 0 ] && add "$(entry lvm "$n" "$d" ",\"lv\":\"$lv\"")"
        continue ;;
      md*)
        mu="$(tr -d '\n-' < "$d/md/uuid" 2>/dev/null | tr -c 'A-Za-z0-9' '_')"
        X=""; [ -n "$mu" ] && X=",\"md_uuid\":\"$mu\""
        [ "$(cat "$d/size")" -gt 0 ] && add "$(entry raid "$n" "$d" "$X")"
        continue ;;
    esac
    X=""
    case "$(cat "$d/queue/rotational" 2>/dev/null)" in 0) X=",\"rotational\":false" ;; 1) X=",\"rotational\":true" ;; esac
    s="$(token "$d/serial" "$d/device/serial")"; [ -n "$s" ] && X="$X,\"serial\":\"$s\""
    w="$(token "$d/wwid" "$d/device/wwid")"; [ -n "$w" ] && X="$X,\"wwn\":\"$w\""
    add "$(entry disk "$n" "$d" "$X")"
    for p in "$d/$n"*; do
      [ -r "$p/partition" ] || continue
      add "$(entry partition "${p##*/}" "$p" ",\"parent\":\"$n\"")"
    done
  done
}

# The hardware model from the firmware tables, when there are any (virtual machines and servers have them).
# shellcheck disable=SC1003  # tr deletes double quotes and backslashes.
MODEL="$(cat /sys/class/dmi/id/sys_vendor /sys/class/dmi/id/product_name 2>/dev/null | tr '\n' ' ' | tr -cd ' -~' | tr -d '"\\' | sed 's/ *$//')"

# PCI display adapters (class 03xx): slot and ids. The admin node names them and decides which are discrete.
GPUS=""
for d in /sys/bus/pci/devices/*; do
  [ -r "$d/class" ] || continue
  case "$(cat "$d/class")" in 0x03*) ;; *) continue ;; esac
  gv="$(sed 's/^0x//' "$d/vendor")"; gd="$(sed 's/^0x//' "$d/device")"
  GPUS="$GPUS${GPUS:+,}{\"slot\":\"${d##*/}\",\"vendor_id\":\"$gv\",\"device_id\":\"$gd\"}"
done

OTHERS=""
for n in /sys/class/net/*; do
  name="${n##*/}"
  [ "$name" = lo ] || [ "$name" = "$IFACE" ] && continue
  # Virtual devices (bridges, tunnels) are not physical NICs.
  case "$(readlink -f "$n")" in */virtual/*) continue ;; esac
  OTHERS="$OTHERS${OTHERS:+,}\"$(cat "$n/address")\""
done

# SSH. The state is installing (no sshd yet), no-keys (sshd installed, no key stored, so it does not run) or ready
# (sshd runs and the stored keys log in). tools says whether the disk tools are installed. host_key is the fingerprint
# of the ed25519 host key. Every boot makes a new one, so the operator compares it with what the nodes page shows.
SSHD_CONF=/tmp/appliance-sshd.conf
SSHD_PID=/run/appliance-sshd.pid
SSH_STATE=installing
HOST_KEY=""
ssh_json() {
  T=false; [ -f /tmp/tools-installed ] && T=true
  J="\"ssh\":{\"state\":\"$SSH_STATE\",\"tools\":$T"
  [ -n "$HOST_KEY" ] && J="$J,\"host_key\":\"$HOST_KEY\""
  echo "$J}"
}

build_json() {
  collect_disks
  J="{\"mac\":\"$MAC\",\"ip\":\"$IP\",\"arch\":\"$ARCH\",\"memory_bytes\":$MEM,\"cpu_cores\":$CORES"
  [ -n "$MHZ" ] && J="$J,\"cpu_mhz\":$MHZ"
  [ -n "$MODEL" ] && J="$J,\"model\":\"$MODEL\""
  echo "$J,\"disks\":[$DISKS],\"gpus\":[$GPUS],\"other_macs\":[$OTHERS],$(ssh_json)}"
}

post() { # post PATH BODY
  wget -q -O /dev/null --header 'Content-Type: application/json' --post-data "$2" "$BASE$1"
}

# sshd, then the disk tools, in the background: the first post must not wait for the repository. Both retry until
# apk works. Only root logs in, and only with a key.
(
  until apk add --no-cache openssh >/dev/null 2>&1; do sleep 5; done
  ssh-keygen -A >/dev/null 2>&1
  touch /tmp/ssh-installed
  until apk add --no-cache parted sfdisk util-linux e2fsprogs xfsprogs lvm2 mdadm >/dev/null 2>&1; do sleep 5; done
  touch /tmp/tools-installed
) &

sshd_running() { [ -f "$SSHD_PID" ] && kill -0 "$(cat "$SSHD_PID")" 2>/dev/null; }

# Fetch the stored keys. With a key, write authorized_keys and keep sshd running. Without one, stop sshd. A failed
# fetch changes nothing, so an admin node that restarts does not lock the operator out.
refresh_ssh() {
  [ -f /tmp/ssh-installed ] || return 0
  HOST_KEY="$(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null | awk '{ print $2 }')"
  keys="$(wget -q -O - "$BASE/inventory/ssh-keys" 2>/dev/null)" || return 0
  if [ -n "$keys" ]; then
    mkdir -p /root/.ssh && chmod 700 /root/.ssh
    printf '%s\n' "$keys" > /root/.ssh/authorized_keys.new && chmod 600 /root/.ssh/authorized_keys.new \
      && mv /root/.ssh/authorized_keys.new /root/.ssh/authorized_keys
    if ! sshd_running; then
      cat > "$SSHD_CONF" <<CONF
Port 22
HostKey /etc/ssh/ssh_host_ed25519_key
PidFile $SSHD_PID
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
AuthorizedKeysFile /root/.ssh/authorized_keys
CONF
      /usr/sbin/sshd -f "$SSHD_CONF" && say "sshd started"
    fi
    SSH_STATE=ready
  else
    rm -f /root/.ssh/authorized_keys
    if sshd_running; then kill "$(cat "$SSHD_PID")"; say "sshd stopped, no key is stored"; fi
    SSH_STATE=no-keys
  fi
}

JSON="$(build_json)"
until post /inventory/discover "$JSON"; do say "discovery post failed, retrying"; sleep 3; JSON="$(build_json)"; done
LAST="$JSON"
say "reported $MAC $IP"

# Any connection to this port reboots the node. busybox nc serves one connection per run.
( while true; do nc -l -p "$REBOOT_PORT" -e /sbin/reboot; sleep 1; done ) &

# Liveness is push based: the listener cannot double as a probe, since a probe would reboot the node.
# A change of the facts (a disk that the operator changed, sshd that came up) goes out as a new discovery post, which
# also counts as the heartbeat.
while true; do
  sleep "$HEARTBEAT_SECONDS"
  refresh_ssh
  JSON="$(build_json)"
  if [ "$JSON" != "$LAST" ]; then
    post /inventory/discover "$JSON" && { LAST="$JSON"; say "facts changed, reported again"; }
  else
    post /inventory/heartbeat "{\"mac\":\"$MAC\"}" || post /inventory/discover "$JSON"
  fi
done
