#!/usr/bin/env bash
# The external VIP moves between admin1 and admin2 by VRRP adverts on the internal network (security review
# finding 4). Needs admin1 and admin2 joined, admin1 holding the external VIP. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
XVIP=192.168.105.250
ext_of() { vm "$1" "ip -o -4 addr show | awk '/ 192\\.168\\.105\\./ {print \$2; exit}'"; }
holds() { vm "$1" "ip -o -4 addr show | grep -c ' $XVIP/'"; }
# The MAC that this host's ARP table has for the VIP, after a ping. Two digit hex, as /sys gives it.
host_mac() { ping -c 1 -t 2 $XVIP >/dev/null 2>&1 || ping -c 1 -W 2 $XVIP >/dev/null 2>&1
  { arp -n $XVIP 2>/dev/null || ip neigh show $XVIP; } | grep -oE '([0-9a-f]{1,2}:){5}[0-9a-f]{1,2}' | awk -F: '{for (i = 1; i <= NF; i++) printf "%s%02s", (i > 1 ? ":" : ""), $i; print ""}' | tr ' ' 0; }
E1=$(ext_of 1); E2=$(ext_of 2); I1=$(vm 1 "ip -o -4 addr show | awk '/ 10\\.10\\.0\\./ {print \$2; exit}'")
M1=$(vm 1 "cat /sys/class/net/$E1/address"); M2=$(vm 2 "cat /sys/class/net/$E2/address")
[ -n "$E1" ] && [ -n "$E2" ] && [ -n "$I1" ] || { echo "FAIL interfaces not found"; exit 1; }

echo "=== config"
check "VI_EXTERNAL advertises on the internal interface" \
  "$(vm 1 "sudo awk '/vrrp_instance VI_EXTERNAL/ {f = 1} f && /^ *interface / {print \$2; exit}' /etc/keepalived/keepalived.conf")" "$I1"
check "the external interface takes no VRRP" "$(vm 1 "sudo iptables -S APPL-INPUT | grep -E -- '-i $E1 .*-p (112|vrrp)' | wc -l | tr -d ' '")" 0
check "admin1 holds the external VIP" "$(holds 1)" 1
check "admin2 does not: it hears admin1 on the internal network" "$(holds 2)" 0
check "this host reaches the VIP at admin1" "$(host_mac)" "$M1"

echo "=== keepalived of admin1 stops"
vm 1 "sudo systemctl stop keepalived"
wait_until 30 "admin2 takes the external VIP" "[ \"\$(holds 2)\" = 1 ]"
check "this host reaches the VIP at admin2" "$(host_mac)" "$M2"
vm 1 "sudo systemctl start keepalived"
wait_until 30 "admin1 takes it back by priority" "[ \"\$(holds 1)\" = 1 ] && [ \"\$(holds 2)\" = 0 ]"
check "this host reaches the VIP at admin1 again" "$(host_mac)" "$M1"

echo "=== the external link of admin1 goes down for 40 s"
# The SSH session runs over that link, so the link comes back by itself.
vm 1 "sudo systemd-run --unit vrrptest-link --collect sh -c 'ip link set $E1 down; sleep 40; ip link set $E1 up'" >/dev/null
wait_until 30 "admin2 takes the external VIP" "[ \"\$(holds 2)\" = 1 ]"
wait_until 120 "admin1 holds it again after the link is back" "[ \"\$(holds 1)\" = 1 ] && [ \"\$(holds 2)\" = 0 ]"
check "this host reaches the VIP at admin1 after the link" "$(host_mac)" "$M1"
echo "=== VRRPTEST END"
