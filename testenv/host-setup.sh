#!/usr/bin/env bash
# Linux host networks for testenv.sh, as root: sudo testenv/host-setup.sh [up | down]
#   k8sapp0  external segment: the host has 192.168.105.1/24, NAT to the host's default route, and DNS from dnsmasq
#   k8sapp1  internal segment: no host address, so the host never answers the appliance's DHCP or VRRP
# QEMU attaches VMs through its bridge helper, which needs an "allow" line per bridge in /etc/qemu/bridge.conf
# (/etc/qemu-kvm/bridge.conf for RHEL's qemu-kvm).
# Nothing here survives a reboot of the host: run it again after one. "down" removes it all.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/host.sh"
[ "$HOST_OS" = linux ] || { echo "host-setup.sh is for Linux. The Mac uses socket_vmnet and vde_switch." >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run as root: sudo $0 ${1:-up}" >&2; exit 2; }
NET=192.168.105.0/24 GW=192.168.105.1 PID=/run/k8sapp-dnsmasq.pid
confs() { echo /etc/qemu/bridge.conf; [ -d /etc/qemu-kvm ] && echo /etc/qemu-kvm/bridge.conf; return 0; }
fw() { command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; }

# rules add|del: forward and NAT rules. Docker sets the FORWARD policy to DROP, so the bridges get explicit accepts.
rules() {
  local op=$1 b
  if command -v iptables >/dev/null; then
    for b in "$EXT_BRIDGE" "$INT_BRIDGE"; do
      for dir in -i -o; do
        if [ "$op" = add ]; then iptables -C FORWARD "$dir" "$b" -j ACCEPT 2>/dev/null || iptables -I FORWARD "$dir" "$b" -j ACCEPT
        else iptables -D FORWARD "$dir" "$b" -j ACCEPT 2>/dev/null || true; fi
      done
    done
    if [ "$op" = add ]; then
      iptables -t nat -C POSTROUTING -s "$NET" ! -o "$EXT_BRIDGE" -j MASQUERADE 2>/dev/null \
        || iptables -t nat -A POSTROUTING -s "$NET" ! -o "$EXT_BRIDGE" -j MASQUERADE
    else iptables -t nat -D POSTROUTING -s "$NET" ! -o "$EXT_BRIDGE" -j MASQUERADE 2>/dev/null || true; fi
  elif command -v nft >/dev/null; then
    nft delete table ip k8sapp 2>/dev/null || true
    [ "$op" = add ] && nft -f - <<NFT
table ip k8sapp {
  chain forward { type filter hook forward priority -10; iifname { "$EXT_BRIDGE", "$INT_BRIDGE" } accept; oifname { "$EXT_BRIDGE", "$INT_BRIDGE" } accept; }
  chain post { type nat hook postrouting priority 100; ip saddr $NET oifname != "$EXT_BRIDGE" masquerade; }
}
NFT
  else
    echo "neither iptables nor nft found" >&2; return 1
  fi
  # firewalld filters in its own tables: the trusted zone accepts the bridges there.
  if fw; then
    for b in "$EXT_BRIDGE" "$INT_BRIDGE"; do
      if [ "$op" = add ]; then firewall-cmd -q --zone=trusted --add-interface="$b" || true
      else firewall-cmd -q --zone=trusted --remove-interface="$b" 2>/dev/null || true; fi
    done
  fi
}

up() {
  local b
  for b in "$EXT_BRIDGE" "$INT_BRIDGE"; do
    ip link show "$b" >/dev/null 2>&1 || ip link add "$b" type bridge
    ip link set "$b" up
  done
  ip -4 addr show dev "$EXT_BRIDGE" | grep -q " $GW/" || ip addr add "$GW/24" dev "$EXT_BRIDGE"
  sysctl -q -w net.ipv4.ip_forward=1
  rules add
  # DNS only, on the external gateway address. The admin VMs use it as their resolver.
  if ! { [ -f $PID ] && kill -0 "$(cat $PID)" 2>/dev/null; }; then
    command -v dnsmasq >/dev/null || { echo "dnsmasq not found. $(install_hint)" >&2; return 1; }
    # --conf-file=/dev/null: the host's own dnsmasq.conf may serve other interfaces or DHCP.
    dnsmasq --conf-file=/dev/null --listen-address="$GW" --bind-interfaces --except-interface=lo --pid-file=$PID
  fi
  local conf
  for conf in $(confs); do
    mkdir -p "${conf%/*}"
    for b in "$EXT_BRIDGE" "$INT_BRIDGE"; do grep -qsx "allow $b" "$conf" || echo "allow $b" >> "$conf"; done
    chmod 644 "$conf"
  done
  echo "bridges $EXT_BRIDGE ($GW/24, NAT, DNS) and $INT_BRIDGE are up. Check with: testenv/testenv.sh doctor"
}

down() {
  local b
  [ -f $PID ] && kill "$(cat $PID)" 2>/dev/null || true
  rm -f $PID
  rules del
  for b in "$EXT_BRIDGE" "$INT_BRIDGE"; do ip link del "$b" 2>/dev/null || true; done
  local conf
  for conf in $(confs); do [ -f "$conf" ] && sed -i "/^allow \($EXT_BRIDGE\|$INT_BRIDGE\)$/d" "$conf"; done
  echo "bridges removed"
}

case "${1:-up}" in up) up ;; down) down ;; *) sed -n '2,7p' "$0"; exit 2 ;; esac
