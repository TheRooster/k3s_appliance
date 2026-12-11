#!/usr/bin/env bash
# Shared operation queue with leases. A requested op runs on any admin node; a node never takes its
# own removal; nothing starts while an item holds a live lease; an expired lease is failed by another
# node; the lease thread renews, stops quietly after a normal finish, and exits on a lost lease or a
# lost database. Uses ops that fail at once (unknown target), so nothing in the cluster changes.
# Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 2 "$1"; }
op() { sql "select $1 from node_ops where op_id = $2"; }
# add KIND TARGET: queue an op as the backend does, print its id.
add() { sql "insert into node_ops (kind, target, created_by) values ('$1', '$2', 'queuetest') returning op_id;
             select pg_notify('admin_join', '')" | head -1; }
svc() { for n in $2; do vm $n "sudo systemctl $1 k8s-admin-join"; done; }
cleanup() { svc start "1 2 3 4"; sql "delete from node_ops where created_by = 'queuetest'" >/dev/null; }
trap cleanup EXIT

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
check "lease columns" "$(sql "select count(*) from information_schema.columns where column_name = 'lease_until'")" 2
check "nothing running" "$(sql "select (select count(*) from node_ops where state in ('requested', 'running')) + (select count(*) from admin_join_tokens where state = 'running')")" 0
for n in 1 2 3 4; do check "admin$n join service" "$(vm $n 'systemctl is-active k8s-admin-join')" active; done

echo "=== any node takes a requested op"
id=$(add remove_admin nosuch)
wait_until 60 "op $id finished" "[ \"\$(op state $id)\" = failed ]"
check "handler ran" "$(op message $id)" "nosuch is not an admin node"
c=$(op controller $id); echo "taken by $c"
check "taken by an admin node" "$(echo "$c" | grep -c '^admin[1-4]$')" 1

echo "=== a node is the only one up: it runs others' ops, never its own removal"
svc stop "1 3 4"
id=$(add remove_admin nosuch)
wait_until 60 "admin2 ran op $id" "[ \"\$(op state $id)\" = failed ]"
check "controller" "$(op controller $id)" admin2
own=$(add remove_admin admin2)
sleep 40
check "own removal left waiting" "$(op state $own)" requested
sql "delete from node_ops where op_id = $own" >/dev/null

echo "=== a live lease blocks the queue, an expired one is failed"
held=$(sql "insert into node_ops (kind, target, controller, state, progress, lease_until, created_by)
            values ('remove_admin', 'held', 'admin1', 'running', 'step 3 of 8', now() + interval '10 minutes', 'queuetest') returning op_id" | head -1)
id=$(add remove_admin nosuch)
sleep 40
check "waits behind the live lease" "$(op state $id)" requested
check "held op still running" "$(op state $held)" running
sql "update node_ops set lease_until = now() - interval '1 second' where op_id = $held; select pg_notify('admin_join', '')" >/dev/null
wait_until 60 "expired op failed" "[ \"\$(op state $held)\" = failed ]"
m=$(op message $held); echo "message: $m"
check "message names the node and the step" "$(echo "$m" | grep -c 'admin1 stopped renewing its lease.*last step: step 3 of 8')" 1
wait_until 60 "queued op ran after it" "[ \"\$(op state $id)\" = failed ]"
check "queued op controller" "$(op controller $id)" admin2
svc start "1 3 4"

echo "=== lease thread on admin2"
# lease CASE ROW: run the Lease thread of the service on a held row with a 12 s lease, print the exit code.
cat > /private/tmp/claude-501/s/092159987767/scratchpad/queuetest-lease.py <<'PY'
import os, time, psycopg2
from reconciler import admin_join as a
dsn = os.environ["ADMIN_JOIN_DSN"]
case, row = os.environ["CASE"], int(os.environ["ROW"])
c = psycopg2.connect(dsn)
c.autocommit = True
q = lambda s: c.cursor().execute(s, (row,))
l = a.Lease(dsn.replace("@", "x@", 1) if case == "nodb" else dsn, "node_ops", "op_id", row, "admin2")
l.start()
if case == "renew":
    time.sleep(30); l.stop()
elif case == "finish":
    time.sleep(3); q("update node_ops set state = 'done' where op_id = %s"); time.sleep(20); l.stop()
elif case == "reaped":
    time.sleep(3); q("update node_ops set state = 'failed', lease_until = now() - interval '1 second' where op_id = %s"); time.sleep(30)
else:
    time.sleep(40)
print("alive")
PY
vm 2 'cat > /tmp/queuetest-lease.py' < /private/tmp/claude-501/s/092159987767/scratchpad/queuetest-lease.py
lease() { vm 2 "sudo bash -c 'set -a; . /etc/k8s-appliance/admin-join.env; set +a; cd /tmp; LEASE_SECONDS=12 CASE=$1 ROW=$2 PYTHONPATH=/opt/k8s-appliance/lib timeout 60 python3 /tmp/queuetest-lease.py 2>&1; echo exit=\$?'"; }
row() { sql "insert into node_ops (kind, target, controller, state, lease_until, created_by)
             values ('remove_admin', 'lease-$1', 'admin2', 'running', now() + interval '12 seconds', 'queuetest') returning op_id" | head -1; }
svc stop "1 2 3 4"   # no service may reap the test rows
r=$(row renew); t0=$(sql "select lease_until from node_ops where op_id = $r")
out=$(lease renew $r); echo "$out" | tail -1
check "renewed for 30 s with a 12 s lease" "$(echo "$out" | tail -2 | tr '\n' ' ')" "alive exit=0 "
check "lease moved on" "$(sql "select lease_until > '$t0'::timestamptz + interval '15 seconds' from node_ops where op_id = $r")" t
r=$(row finish); out=$(lease finish $r)
check "normal finish stops quietly" "$(echo "$out" | tail -2 | tr '\n' ' ')" "alive exit=0 "
r=$(row reaped); out=$(lease reaped $r); echo "$out" | grep -o 'no longer.*' | head -1
check "reaped row exits the process" "$(echo "$out" | tail -1)" exit=3
r=$(row nodb); out=$(lease nodb $r); echo "$out" | grep -o 'not renewed for.*' | head -1
check "no database for 10 s exits the process" "$(echo "$out" | tail -1)" exit=3
svc start "1 2 3 4"
sql "delete from node_ops where created_by = 'queuetest'" >/dev/null

echo "=== idempotent"
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo "ALL PASS"
