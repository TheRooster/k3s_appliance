#!/usr/bin/env bash
# Open items 1 and 2: a stale template version that no node runs does not block a config write, one a
# node runs does; a worker that stays not Ready goes to 'lost' and comes back 'active'.
# Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 2 "$1"; }
# ports LIST: set admin2's internal_admin_tcp_ports through the write path. Prints True or the error.
ports() { vm 2 "sudo bash -c '. /etc/k8s-appliance/backend.env; ADMIN_DSN=\"\$ADMIN_DSN\" PYTHONPATH=/opt/k8s-appliance/lib python3 -c \"
import os, psycopg2
from reconciler.pipeline import update_config_data
conn = psycopg2.connect(os.environ[\\\"ADMIN_DSN\\\"])
try:
    print(update_config_data(conn, \\\"iptables\\\", \\\"admin2\\\", lambda d: dict(d, internal_admin_tcp_ports=[$1])))
except ValueError as exc:
    print(exc)\"'"; }
ORIG="22, 2379, 2380, 5432, 8008, 10250"
W=b314cd51-680f-4ee4-a1bf-eaa86e33ae89
wstatus() { sql "select status from worker_nodes where node_id = '$W'"; }
wready() { sql "select coalesce(k8s_ready::text, 'null') from worker_nodes where node_id = '$W'"; }
cleanup() {
  sql "delete from config_templates where app_version = '0.0-stale'; delete from config_rendered where app_version = '0.0-stale';
       delete from config_apply_status where node_id = 'ghost'" >/dev/null
  for n in 1 2 3 4; do vm $n 'sudo rm -rf /etc/systemd/system/k8s-node-sync.service.d/test.conf; sudo systemctl daemon-reload; sudo systemctl restart k8s-node-sync'; done
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi

echo "=== item 1: stale template"
check "data as expected" "$(sql "select data -> 'internal_admin_tcp_ports' from config_data where app_name = 'iptables' and scope = 'admin2'")" "[22, 2379, 2380, 5432, 8008, 10250]"
wait_until 120 "every node reports its app version" "[ \"\$(sql 'select count(*) from config_apply_status where app_version is null')\" = 0 ]"
check "iptables version on admin2" "$(sql "select app_version is not null from config_apply_status where app_name = 'iptables' and node_id = 'admin2'")" t
sql "insert into config_templates (app_name, app_version, template, created_at)
     values ('iptables', '0.0-stale', '{{ no_such_key }}', now() - interval '1 year')" >/dev/null
check "write with a stale version present" "$(ports "$ORIG, 9998")" True
check "no hash row for the stale version" "$(sql "select count(*) from config_rendered where app_version = '0.0-stale'")" 0
wait_until 90 "admin2 applied" "[ \"\$(sql \"select status from config_apply_status where app_name = 'iptables' and node_id = 'admin2'\")\" = ok ] && [ \"\$(vm 2 'sudo iptables -S APPL-INPUT' | grep -c 'dport 9998')\" = 1 ]"
sql "insert into config_apply_status (app_name, node_id, app_version, status) values ('iptables', 'ghost', '0.0-stale', 'ok')" >/dev/null
r=$(ports "$ORIG"); echo "write: $r"
check "a version a node runs blocks the write" "$(echo "$r" | grep -c 'iptables 0.0-stale does not render')" 1
check "data unchanged" "$(sql "select data -> 'internal_admin_tcp_ports' @> '[9998]' from config_data where app_name = 'iptables' and scope = 'admin2'")" t
sql "delete from config_apply_status where node_id = 'ghost'" >/dev/null
check "write again" "$(ports "$ORIG")" True
sql "delete from config_templates where app_version = '0.0-stale'" >/dev/null
wait_until 90 "admin2 back to the old ports" "[ \"\$(vm 2 'sudo iptables -S APPL-INPUT' | grep -c 'dport 9998')\" = 0 ]"

echo "=== item 2: lost and back"
for n in 1 2 3 4; do vm $n 'sudo mkdir -p /etc/systemd/system/k8s-node-sync.service.d
  printf "[Service]\nEnvironment=LOST_AFTER=30\n" | sudo tee /etc/systemd/system/k8s-node-sync.service.d/test.conf >/dev/null
  sudo systemctl daemon-reload; sudo systemctl restart k8s-node-sync'; done
check "worker active" "$(wstatus)" active
check "worker Ready" "$(wready)" true
t=$(date -u '+%Y-%m-%d %H:%M:%S')
echo quit | nc -U -w 2 $S/worker.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker.pid
wait_until 180 "worker not Ready" "[ \"\$(wready)\" = false ]"
wait_until 120 "worker lost" "[ \"\$(wstatus)\" = lost ]"
check "lost logged" "$(for n in 1 2 3 4; do vm $n "sudo journalctl -u k8s-node-sync --since '$t' --no-pager"; done | grep -c "now lost: $W")" 1
$T worker
wait_until 1200 "worker Ready again" "[ \"\$(wready)\" = true ]"
wait_until 120 "worker active again" "[ \"\$(wstatus)\" = active ]"
cleanup
echo "=== idempotent"
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo "ALL PASS"
