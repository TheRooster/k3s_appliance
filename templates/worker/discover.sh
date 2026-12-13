#!/bin/sh
# Default discovery script (design doc 5.1 step 3). Runs on a diskless Alpine worker.
# Reports this node to the admin inventory API, keeps a heartbeat going, and listens on a TCP
# port for the operator's reboot request. Uses only busybox tools, so no package is needed.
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

# Per disk: name, size, solid state, and what survives a reboot (filesystem UUID, serial, WWN).
DISKS=""
for d in /sys/block/*; do
  n="${d##*/}"
  case "$n" in loop*|ram*|zram*|nbd*|sr*|fd*) continue ;; esac
  [ -r "$d/size" ] || continue
  J="{\"name\":\"$n\",\"size_bytes\":$(( $(cat "$d/size") * 512 ))"
  case "$(cat "$d/queue/rotational" 2>/dev/null)" in 0) J="$J,\"rotational\":false" ;; 1) J="$J,\"rotational\":true" ;; esac
  u="$(blkid "/dev/$n" 2>/dev/null | sed -n 's/.* UUID="\([^"]*\)".*/\1/p' | head -n 1 | tr -d '\n' | tr -c 'A-Za-z0-9._-' '_')"
  [ -n "$u" ] && J="$J,\"uuid\":\"$u\""
  s="$(token "$d/serial" "$d/device/serial")"; [ -n "$s" ] && J="$J,\"serial\":\"$s\""
  w="$(token "$d/wwid" "$d/device/wwid")"; [ -n "$w" ] && J="$J,\"wwn\":\"$w\""
  DISKS="$DISKS${DISKS:+,}$J}"
done

# The hardware model from the firmware tables, when there are any (virtual machines and servers have them).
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

JSON="{\"mac\":\"$MAC\",\"ip\":\"$IP\",\"arch\":\"$ARCH\",\"memory_bytes\":$MEM,\"cpu_cores\":$CORES"
[ -n "$MHZ" ] && JSON="$JSON,\"cpu_mhz\":$MHZ"
[ -n "$MODEL" ] && JSON="$JSON,\"model\":\"$MODEL\""
JSON="$JSON,\"disks\":[$DISKS],\"gpus\":[$GPUS],\"other_macs\":[$OTHERS]}"

post() { # post PATH BODY
  wget -q -O /dev/null --header 'Content-Type: application/json' --post-data "$2" "$BASE$1"
}

until post /inventory/discover "$JSON"; do say "discovery post failed, retrying"; sleep 3; done
say "reported $MAC $IP"

# Any connection to this port reboots the node. busybox nc serves one connection per run.
( while true; do nc -l -p "$REBOOT_PORT" -e /sbin/reboot; sleep 1; done ) &

# Liveness is push based: the listener cannot double as a probe, since a probe would reboot the node.
while true; do
  sleep "$HEARTBEAT_SECONDS"
  post /inventory/heartbeat "{\"mac\":\"$MAC\"}" || post /inventory/discover "$JSON"
done
