#!/usr/bin/env bash
# D1: worker deprovision. Active worker with a PodDisruptionBudget (drain fails, worker stays),
# then without (drained, powered off, everything deleted), a pre_config worker, and the same MAC
# booting again as a new node that joins k3s. Stops at the first failure. Every wait has a limit.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; S=testenv/.state; D=$S/scripts; U=https://192.168.105.250:8443; C=/tmp/d1cookie
MAC=52:54:00:00:03:01; HEX=525400000301
a1() { $T ssh "$@" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
su_sql() { printf '%s\n' "$1" | a1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Content-Type: application/json' "$@"; }
kc() { a1 "sudo k3s kubectl $*"; }
node_of() { su_sql "select node_id from worker_nodes where current_mac = '$MAC'" | tr -d '[:space:]'; }
# deprov ID: request the removal, print the op id.
deprov() { api -X POST $U/api/nodes/$1/deprovision | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])'; }
op_state() { su_sql "select state from node_ops where op_id = $1"; }
wait_op() { local end=$((SECONDS + $2)); until [ "$(op_state $1)" = done ] || [ "$(op_state $1)" = failed ]; do
  [ $SECONDS -lt $end ] || { echo "FAIL timeout: op $1"; exit 1; }; sleep 10; done; op_state $1; }
# boot_active: start the worker VM, pre-config it, wait for active and Ready. Prints the node id.
boot_active() {
  WORKER_MAC=$MAC $T worker >/dev/null
  wait_until 900 "worker discovered" '[ -n "$(node_of)" ]' >&2
  local id; id=$(node_of)
  check "pre-config" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"os":"alpine","mounts":[]}' $U/api/nodes/$id/pre-config)" 200 >&2
  check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$id/reboot)" 200 >&2
  wait_until 1200 "worker active and Ready" "[ \"\$(su_sql \"select status || '|' || k8s_ready from worker_nodes where node_id='$id'\")\" = 'active|true' ]" >&2
  echo "$id"
}

$D/update.sh || exit 1
check "login" "$(api -o /dev/null -w '%{http_code}' -d '{"username":"admin","password":"testpass123"}' $U/api/login)" 200
check "unknown node" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/00000000-0000-0000-0000-000000000000/deprovision)" 404

# STAGE=preconfig resumes with the pre_config worker already discovered.
if [ "${STAGE:-}" != preconfig ]; then
echo "=== active worker, drain blocked by a PodDisruptionBudget"
ID=$(boot_active) || exit 1
NODE=$(kc "get nodes -l appliance/node-id=$ID -o name" | sed 's|node/||')
echo "worker $ID is k3s node $NODE"
kc "create deployment d1-app --image=docker.io/library/busybox:stable -- sleep 86400" >/dev/null
kc "patch deployment d1-app -p '{\"spec\":{\"template\":{\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"$NODE\"}}}}}'" >/dev/null
kc "create poddisruptionbudget d1-pdb --selector=app=d1-app --max-unavailable=0" >/dev/null
wait_until 600 "test pod running on $NODE" "[ \"\$(kc 'get pods -l app=d1-app --field-selector status.phase=Running -o name' | wc -l | tr -d ' ')\" = 1 ]"
OP=$(deprov $ID)
check "second request while the first is open" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/deprovision)" 409
check "blocked drain fails the op" "$(wait_op $OP 900)" failed
su_sql "select message from node_ops where op_id = $OP" | head -2
check "node uncordoned" "$(kc "get node $NODE -o jsonpath='{.spec.unschedulable}'")" ""
check "worker still Ready" "$(su_sql "select status || '|' || k8s_ready from worker_nodes where node_id='$ID'")" "active|true"
check "worker VM still running" "$(kill -0 $(cat $S/worker.pid) 2>/dev/null && echo yes)" yes

echo "=== active worker, removal"
kc "delete poddisruptionbudget d1-pdb" >/dev/null
OP=$(deprov $ID)
check "removal op" "$(wait_op $OP 900)" done
su_sql "select message from node_ops where op_id = $OP"
wait_until 120 "worker VM powered off" "! kill -0 \$(cat $S/worker.pid)"
rm -f $S/worker.pid
check "k3s node gone" "$(kc "get node $NODE -o name --ignore-not-found")" ""
check "node-password secret gone" "$(kc "get secret -n kube-system $NODE.node-password.k3s -o name --ignore-not-found")" ""
check "poweroff job gone" "$(kc "get jobs -n kube-system -l app=appliance-poweroff -o name")" ""
check "test pod not running" "$(kc 'get pods -l app=d1-app --field-selector status.phase=Running -o name' | wc -l | tr -d ' ')" 0
check "rows gone" "$(su_sql "select (select count(*) from worker_nodes where node_id='$ID') + (select count(*) from worker_node_mac_history where node_id='$ID')")" 0
check "lease gone" "$(su_sql "select count(*) from lease4 where hwaddr = '\\x$HEX'")" 0
check "no token left" "$(su_sql "select count(*) from config_data, jsonb_each_text(data -> 'tokens') t where app_name = 'nginx' and scope = 'global' and t.value = '$ID'")" 0
kc "delete deployment d1-app" >/dev/null

echo "=== pre_config worker"
WORKER_MAC=$MAC $T worker >/dev/null
wait_until 900 "same MAC discovered again" '[ -n "$(node_of)" ]'
ID2=$(node_of)
[ "$ID2" != "$ID" ] && echo "PASS new UUID ($ID2)" || { echo "FAIL same UUID $ID2"; exit 1; }
else
ID=none; ID2=$(node_of)
fi
OP=$(deprov $ID2)
check "pre_config removal op" "$(wait_op $OP 300)" done
check "pre_config rows gone" "$(su_sql "select count(*) from worker_nodes where node_id='$ID2'")" 0
check "pre_config lease gone" "$(su_sql "select count(*) from lease4 where hwaddr = '\\x$HEX'")" 0

echo "=== same MAC boots again and joins k3s"
echo system_reset | nc -U -w 2 $S/worker.mon >/dev/null 2>&1
wait_until 900 "discovered after reset" '[ -n "$(node_of)" ]'
ID3=$(node_of)
[ "$ID3" != "$ID2" ] && [ "$ID3" != "$ID" ] && echo "PASS third UUID ($ID3)" || { echo "FAIL reused UUID $ID3"; exit 1; }
check "pre-config" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"os":"alpine","mounts":[]}' $U/api/nodes/$ID3/pre-config)" 200
check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID3/reboot)" 200
wait_until 1200 "new node active and Ready" "[ \"\$(su_sql \"select status || '|' || k8s_ready from worker_nodes where node_id='$ID3'\")\" = 'active|true' ]"
check "admin1 re-run" "$(a1 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}')" changed=0
echo DONE
