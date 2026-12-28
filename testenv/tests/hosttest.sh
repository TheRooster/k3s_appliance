#!/usr/bin/env bash
# Feature 2 (UI split and hostnames), on the Debian test cluster (admin1, admin2). Deploys the
# repository, then checks the two pages, /api/status, hostname rules and the name of a worker
# that joins and is removed. A worker row from before hostnames (no label) must keep node-<id>.
# Stops at the first failure. SKIP_DEPLOY=1 skips the deploy.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
MAC=52:54:00:00:03:01
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
# body [HOSTNAME]: a pre-config request. Built by printf, since bash 3.2 brace-expands "{$X, ...}" in a word.
body() { if [ $# -gt 0 ]; then printf '{"mounts": [], "hostname": "%s"}' "$1"; else printf '{"mounts": []}'; fi; }
put() { api -o /dev/null -w '%{http_code}' -X PUT -d "$2" $U/api/nodes/$1/pre-config; }
label() { sql "select coalesce(label, 'NULL') from worker_nodes where node_id = '$1'"; }
# fake NAME: a discovered worker row that never boots. Prints its node id.
fake() { sql "insert into worker_nodes (node_id, current_mac, status, hw_facts, last_seen_at, created_at, updated_at)
  values (gen_random_uuid(), '$1', 'pre_config', '{\"disks\": []}', now(), now(), now()) returning node_id" | head -1; }
remove_worker() { # remove_worker ID: queue the removal, wait, print the op id
  local op; op=$(api -X POST $U/api/nodes/$1/deprovision | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])')
  wait_until 1200 "removal $op of $1" "[ \"\$(sql 'select state from node_ops where op_id = $op')\" = done ]" >&2
  echo "$op"
}
cleanup() { sql "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac::text like '02:f2:%');
  delete from worker_nodes where current_mac::text like '02:f2:%'" >/dev/null; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin1 re-run" "$(rerun 1)" changed=0
fi
cleanup

echo "=== migration and pages"
check "migration head" "$(sql 'select version_num from alembic_version')" 0013
check "default pool" "$(sql "select name from node_pools")" kube
for p in /ui/ /ui/apps/ /ui/pools/ /ui/nodes/ /ui/images/ /ui/node/ /ui/admin/ /ui/ui.css /ui/common.js /ui/dashboard.js /ui/pools.js /ui/nodes.js /ui/images.js /ui/node.js /ui/preconfig.js /ui/admin.js; do
  check "GET $p" "$(curl -sk -o /dev/null -w '%{http_code}' $U$p)" 200
done
check "old script is gone" "$(curl -sk -o /dev/null -w '%{http_code}' $U/ui/ui.js)" 404
check "status needs a login" "$(curl -sk -o /dev/null -w '%{http_code}' $U/api/status)" 401
check "login" "$(login)" 200
S=$(api $U/api/status)
check "status pool" "$(echo "$S" | python3 -c 'import json,sys; print(json.load(sys.stdin)["pools"][0]["name"])')" kube
check "status lists the reconcilers" "$(echo "$S" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["reconcilers"]) >= 8)')" True

echo "=== a worker from before hostnames keeps node-<id>"
OLD=$(row node_id)
if [ -n "$OLD" ] && [ "$(label "$OLD")" = NULL ]; then
  wait_until 600 "stale Ready state cleared" "[ \"\$(row \"coalesce(k8s_ready::text, '')\")\" != true ]"
  $T worker
  wait_until 1800 "old worker Ready" "[ \"\$(row \"status || ' ' || coalesce(k8s_ready::text, '')\")\" = 'active true' ]"
  NAME=node-${OLD:0:8}
  check "k3s node name" "$(vm 1 "sudo k3s kubectl get node $NAME --no-headers -o name")" node/$NAME
  check "API hostname" "$(api $U/api/nodes | python3 -c "import json,sys; print([n['hostname'] for n in json.load(sys.stdin)['nodes'] if n['node_id'] == '$OLD'][0])")" "$NAME"
  check "pre-config of an active node leaves the label" "$(put $OLD "$(body)")" 200
  check "label still unset" "$(label $OLD)" NULL
  check "rename of an active node" "$(put $OLD "$(body renamed)")" 409
  OP=$(remove_worker $OLD)
  check "operation keeps the name" "$(sql "select target_name from node_ops where op_id = $OP")" "$NAME"
  check "removal message names the node" "$(sql "select message from node_ops where op_id = $OP" | head -1 | cut -c1-$((${#NAME} + 16)))" "worker $NAME removed"
else
  echo "SKIP no worker row without a label"
fi
sleep 20

echo "=== a new worker is named by the pool"
N=$(sql "select next_number from node_pools where name = 'kube'")
$T worker
wait_until 1500 "worker known" "[ -n \"\$(row node_id)\" ]"
ID=$(row node_id)
wait_until 900 "worker IP reported" "[ -n \"\$(row \"hw_facts ->> 'ip'\")\" ]"
check "unconfigured node has no hostname" "$(api $U/api/nodes | python3 -c "import json,sys; print([n['hostname'] for n in json.load(sys.stdin)['nodes'] if n['node_id'] == '$ID'][0])")" None
check "pre-config without a hostname" "$(put $ID "$(body)")" 200
check "pool name" "$(label $ID)" kube-$N
check "counter" "$(sql "select next_number from node_pools where name = 'kube'")" $((N + 1))
check "saving again keeps the name" "$(put $ID "$(body)")" 200
check "name kept" "$(label $ID)" kube-$N
check "counter kept" "$(sql "select next_number from node_pools where name = 'kube'")" $((N + 1))
check "reboot to the leased address" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
wait_until 1800 "worker active and Ready" "[ \"\$(row \"status || ' ' || coalesce(k8s_ready::text, '')\")\" = 'active true' ]"
check "k3s node name" "$(vm 1 "sudo k3s kubectl get node kube-$N --no-headers -o name")" node/kube-$N
check "rename of an active node" "$(put $ID "$(body renamed)")" 409
check "same name is no rename" "$(put $ID "$(body kube-$N)")" 200

echo "=== name rules, on rows that never boot"
A=$(fake 02:f2:00:00:00:01); B=$(fake 02:f2:00:00:00:02)
check "bad characters" "$(put $A "$(body Bad_Name)")" 400
check "too long" "$(put $A "$(body "$(printf 'a%.0s' $(seq 64))")")" 400
check "name of an admin node" "$(put $A "$(body admin1)")" 409
check "name of a worker" "$(put $A "$(body kube-$N)")" 409
check "typed name" "$(put $A "$(body kube-$((N + 1)))")" 200
check "typed name stored" "$(label $A)" kube-$((N + 1))
check "pool skips a typed name" "$(put $B "$(body)")" 200
check "next free name" "$(label $B)" kube-$((N + 2))
check "typed name can change before the first boot" "$(put $A "$(body rack-a1)")" 200
check "changed" "$(label $A)" rack-a1
sql "delete from worker_nodes where node_id in ('$A', '$B')" >/dev/null
C3=$(fake 02:f2:00:00:00:03)
check "a number is not used twice" "$(put $C3 "$(body)")" 200
check "name after the removed rows" "$(label $C3)" kube-$((N + 3))

echo "=== a row configured before hostnames, removed without a boot"
D=$(fake 02:f2:00:00:00:04)
sql "update worker_nodes set pre_config = '{\"os\": \"alpine\", \"mounts\": []}' where node_id = '$D'" >/dev/null
check "no label" "$(label $D)" NULL
OP=$(remove_worker $D)
check "operation keeps node-<id>" "$(sql "select target_name from node_ops where op_id = $OP")" node-${D:0:8}
check "removal message names the node" "$(sql "select message from node_ops where op_id = $OP" | head -1 | cut -c1-31)" "worker node-${D:0:8} removed"

echo "=== admin join refuses the name of a worker"
J=$(api -X POST $U/api/admin-nodes/join)
TOK=$(echo "$J" | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"].split("\x27")[1])')
ADDR=$(echo "$J" | python3 -c 'import json,sys; print(json.load(sys.stdin)["address"])')
HK=$(vm 2 'cat /etc/ssh/ssh_host_ed25519_key.pub' | awk '{print $1" "$2}')
check "join with a worker's name" "$(vm 2 "curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d '{\"token\":\"$TOK\",\"hostname\":\"kube-$N\",\"address\":\"$ADDR\",\"internal_iface\":\"enp0s2\",\"ssh_host_key\":\"$HK\",\"os\":\"debian 12\"}' http://10.10.0.2/admin-join/request")" 409
sql "update admin_join_tokens set expires_at = now() - interval '1 minute' where state = 'issued'" >/dev/null

echo "=== removal keeps the name"
OP=$(remove_worker $ID)
check "operation keeps the name" "$(sql "select target_name from node_ops where op_id = $OP")" kube-$N
check "removal message names the node" "$(sql "select message from node_ops where op_id = $OP" | head -1 | grep -o "^worker kube-$N removed")" "worker kube-$N removed"
check "API shows the name" "$(api $U/api/nodes | python3 -c "import json,sys; print([o['name'] for o in json.load(sys.stdin)['ops'] if o['op_id'] == $OP][0])")" kube-$N
cleanup
echo "=== HOSTTEST END"
