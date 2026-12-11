#!/usr/bin/env bash
# iptables rollback valve (design 8.7) on admin2: a harmless change applies, a change that closes
# etcd to the peers is rolled back and skipped, a fixed change applies, and a rule deleted by hand
# comes back. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 1 "$1"; }
SD=/var/lib/k8s-appliance/iptables
# ports LIST: set admin2's internal_admin_tcp_ports through the write path.
ports() { vm 1 "sudo bash -c '. /etc/k8s-appliance/backend.env; ADMIN_DSN=\"\$ADMIN_DSN\" PYTHONPATH=/opt/k8s-appliance/lib python3 -c \"
import os, psycopg2
from reconciler.pipeline import update_config_data
conn = psycopg2.connect(os.environ[\\\"ADMIN_DSN\\\"])
print(update_config_data(conn, \\\"iptables\\\", \\\"admin2\\\", lambda d: dict(d, internal_admin_tcp_ports=[$1])))\"'"; }
status() { sql "select status from config_apply_status where app_name = 'iptables' and node_id = 'admin2'"; }
message() { sql "select error_message from config_apply_status where app_name = 'iptables' and node_id = 'admin2'"; }
want() { sql "select r.hash from config_rendered r where r.app_name = 'iptables' and r.scope = 'admin2'" | head -1; }
applied() { sql "select applied_hash from config_apply_status where app_name = 'iptables' and node_id = 'admin2'"; }
rule() { vm 2 "sudo iptables -S APPL-INPUT" | grep -c -- "$1"; }
journal() { vm 2 "sudo journalctl -u iptables-reconciler --since '$1' --no-pager"; }
ORIG="22, 2379, 2380, 5432, 8008, 10250"

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
check "unit name" "$(vm 2 'systemctl is-active iptables-reconciler')" active
for n in 1 2 3 4; do
  wait_until 120 "admin$n recorded its kernel rules" "vm $n 'sudo test -s $SD/kernel'"
  check "admin$n saved the rules before its apply" "$(vm $n "sudo test -s $SD/pre.rules && echo yes")" yes
done
check "current data" "$(sql "select data -> 'internal_admin_tcp_ports' from config_data where app_name = 'iptables' and scope = 'admin2'")" "[22, 2379, 2380, 5432, 8008, 10250]"

echo "=== harmless change"
t=$(date -u '+%Y-%m-%d %H:%M:%S')
check "write" "$(ports "$ORIG, 9999")" True
wait_until 90 "applied" "[ \"\$(applied)\" = \"\$(want)\" ] && [ \"\$(status)\" = ok ]"
check "port 9999 rule live" "$(rule 'dport 9999')" 1
check "no rejected hash" "$(vm 2 "sudo test -e $SD/rejected && echo yes || echo no")" no
check "no rollback" "$(journal "$t" | grep -c 'rolled back')" 0
journal "$t" | grep 'before the apply' | tail -1
check "a peer probed admin2 from outside" "$(journal "$t" | grep 'before the apply' | grep -c 'through admin[134],.*in:2379')" 1

echo "=== change that closes etcd to the peers"
t=$(date -u '+%Y-%m-%d %H:%M:%S')
check "write" "$(ports "22, 5432, 8008, 10250, 9999")" True
wait_until 120 "rolled back" "[ \"\$(status)\" = error ]"
m=$(message); echo "message: $m"
check "message names the lost etcd ports" "$(echo "$m" | grep -c 'in:2379.*in:2380\|in:2380.*in:2379')" 1
check "message says the rules were restored" "$(echo "$m" | grep -c 'restored the rules from before the apply')" 1
check "etcd rule live again" "$(rule 'dport 2379')" 1
check "port 9999 rule still live" "$(rule 'dport 9999')" 1
check "rejected hash stored" "$(vm 2 "sudo cat $SD/rejected")" "$(want)"
check "etcd healthy" "$(vm 2 "$E --endpoints https://10.10.0.3:2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" 4
sql "select pg_notify('config_changed', '{\"app\": \"iptables\", \"scope\": \"admin2\"}')" >/dev/null
sleep 5
check "same config skipped" "$(journal "$t" | grep -c 'skipped, rolled back earlier')" 1
check "status still error" "$(status)" error

echo "=== fixed change"
check "write" "$(ports "$ORIG")" True
wait_until 90 "applied" "[ \"\$(applied)\" = \"\$(want)\" ] && [ \"\$(status)\" = ok ]"
check "port 9999 rule gone" "$(rule 'dport 9999')" 0
check "rejected hash cleared" "$(vm 2 "sudo test -e $SD/rejected && echo yes || echo no")" no

echo "=== rule deleted by hand"
t=$(date -u '+%Y-%m-%d %H:%M:%S')
vm 2 'sudo iptables -D APPL-INPUT -p icmp -j ACCEPT'
check "icmp rule gone" "$(rule 'icmp')" 0
sql "select pg_notify('config_changed', '{\"app\": \"iptables\", \"scope\": \"admin2\"}')" >/dev/null
wait_until 60 "icmp rule back" "[ \"\$(rule icmp)\" = 1 ]"
check "logged as drift" "$(journal "$t" | grep -c 'applied again, the live rules had changed')" 1
check "status ok" "$(status)" ok
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
