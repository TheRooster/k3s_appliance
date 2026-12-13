#!/usr/bin/env bash
# Load balancers step L2b (specs/workloads-lb-plan.md), on the Debian test cluster: the LB_POOL input of the installer,
# its checks, and keepalived holding the pool addresses next to the external VIP.
# SKIP_DEPLOY=1 skips the copy and the install run. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
POOL=192.168.105.240/29
ADDRS='192\.168\.105\.24[1-6]/'
EXT=$(vm 1 "ip -o -4 route show default | awk '{print \$5; exit}'")
# held N: the number of pool addresses on the external interface of admin N.
held() { vm "$1" "ip -o -4 addr show dev $EXT | grep -cE '$ADDRS'"; }
vip_on() { vm "$1" "ip -o -4 addr show dev $EXT | grep -c '192.168.105.250/'"; }
# refused POOL WORDS: the installer check stops on POOL and its message holds WORDS.
refused() { check "pool $1 is refused" "$(vm 1 "cd ~/repo && sudo bash installer/install.sh --non-interactive --check --lb-pool $1 2>&1 | grep -c '$2'")" 1; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== the checks of the pool"
copy_repo 1
refused 192.168.105.248/29 'holds the external VIP'
refused 192.168.105.250/32 'holds the external VIP'
refused 192.168.105.241/29 'host bits set'
refused 10.10.0.64/28 'overlaps the internal network'
refused 172.16.5.0/28 'outside the external subnet'
refused 192.168.104.0/23 'The most is 256'
refused 'fd00::/120' 'IPv4 network'
refused 192.168.105.8/29 'holds the external address of this node'
check "a good pool passes the check" "$(vm 1 "cd ~/repo && sudo bash installer/install.sh --non-interactive --check --lb-pool $POOL 2>&1 | grep -c 'check passed'")" 1
echo "=== install with the pool"
d=$(vm 1 "cd ~/repo && sudo bash installer/install.sh --non-interactive --lb-pool $POOL 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}')
echo "admin1 deploy: $d"; [ -n "$d" ] || { echo "FAIL admin1 deploy"; exit 1; }
copy_repo 2
d=$(vm 2 "cd ~/repo && sudo bash installer/install.sh --non-interactive --lb-pool $POOL 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}')
echo "admin2 deploy: $d"; [ -n "$d" ] || { echo "FAIL admin2 deploy"; exit 1; }
check "admin1 re-run" "$(rerun 1)" changed=0
check "admin2 re-run" "$(rerun 2)" changed=0
fi

echo "=== the data"
for app in haproxy iptables; do
  check "$app data holds the pool" "$(sql "select count(*) from config_data where app_name = '$app' and data ->> 'lb_pool' = '$POOL'")" "$(sql "select count(*) from config_data where app_name = '$app'")"
done
check "keepalived data lists 6 pool addresses" "$(sql "select string_agg(jsonb_array_length(i -> 'extra_vips')::text, ',') from config_data c, jsonb_array_elements(c.data -> 'instances') i where app_name = 'keepalived' and i ->> 'name' = 'VI_EXTERNAL'")" 6,6

echo "=== the addresses follow the VIP"
wait_until 120 "the pool addresses are up" "[ \$(( \$(held 1) + \$(held 2) )) -eq 6 ]"
if [ "$(vip_on 1)" = 1 ]; then M=1; B=2; else M=2; B=1; fi
check "the master holds the VIP" "$(vip_on $M)" 1
check "the master holds all 6 pool addresses" "$(held $M)" 6
check "the backup holds none" "$(held $B)" 0
vm $M 'sudo systemctl stop keepalived'
wait_until 60 "admin$B takes the pool addresses" "[ \"\$(held $B)\" = 6 ]"
check "admin$B holds the VIP too" "$(vip_on $B)" 1
check "the stopped node holds none" "$(held $M)" 0
vm $M 'sudo systemctl start keepalived'
wait_until 60 "admin$M is up again" "systemctl_ok=\$(vm $M 'systemctl is-active keepalived'); [ \"\$systemctl_ok\" = active ]"
check "the pool answers from the host" "$(ping -c 1 -W 2 192.168.105.241 >/dev/null 2>&1 && echo yes || echo no)" yes
echo "=== LBPOOLTEST END"
