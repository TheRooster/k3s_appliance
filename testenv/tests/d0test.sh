#!/usr/bin/env bash
# D0: node_ops queue. Deploys the code, then checks the one-open-op index and that an op waits
# for a running join. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; D=testenv/.state/scripts
a1() { $T ssh "$@" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
# su_sql QUERY: Postgres superuser on the leader through the VIP. be_sql QUERY: as the backend role.
su_sql() { printf '%s\n' "$1" | a1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
be_sql() { printf '%s\n' "$1" | a1 "sudo bash -c '. /etc/k8s-appliance/backend.env; psql -w -tA \"\$ADMIN_DSN\"' 2>&1"; }

$D/update.sh || exit 1
check "migration 0006" "$(su_sql 'select version_num from alembic_version')" 0006
ME=$(a1 'cat /etc/k8s-appliance/node-id')

# Controller "nobody" is no node, so no service takes these rows.
be_sql "insert into node_ops (kind, target, controller, created_by) values ('remove_worker', 'd0-target', 'nobody', 'd0')" >/dev/null
check "second open op for one target refused" "$(be_sql "insert into node_ops (kind, target, controller, created_by) values ('remove_worker', 'd0-target', 'nobody', 'd0')" | grep -c node_ops_one_open)" 1
su_sql "update node_ops set state = 'done' where target = 'd0-target'" >/dev/null
check "new op allowed once the first is closed" "$(be_sql "insert into node_ops (kind, target, controller, created_by) values ('remove_worker', 'd0-target', 'nobody', 'd0') returning 1" | head -1)" 1
su_sql "update node_ops set state = 'done' where target = 'd0-target'" >/dev/null

# A confirmed join to an address nobody holds runs site.yml on the real nodes and fails on the
# joiner. The op is requested after the join, so the service must run it after the join ends.
a1 'sudo systemctl stop k8s-admin-join'
JID=$(su_sql "insert into admin_join_tokens (token_hash, address, controller, created_by, expires_at, state, hostname, internal_iface, ssh_host_key, requested_at, confirmed_by, confirmed_at)
  values (md5(random()::text), '10.10.0.30', '$ME', 'd0', now() + interval '15 minutes', 'confirmed', 'd0ghost', 'enp0s2',
  'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN0kKf/rqglb0aaIEr/jPwWSqnG8utHg/RhjS6TP2ZHY', now(), 'd0', now()) returning join_id" | head -1)
OID=$(be_sql "insert into node_ops (kind, target, controller, created_by) values ('remove_worker', 'd0-order', '$ME', 'd0') returning op_id" | head -1)
since=$(a1 'date "+%Y-%m-%d %H:%M:%S"')
a1 'sudo systemctl start k8s-admin-join'
end=$((SECONDS + 1800))
until [ "$(su_sql "select state from node_ops where op_id = $OID")" = failed ]; do
  [ $SECONDS -lt $end ] || { echo "FAIL timeout: op $OID"; exit 1; }; sleep 10
done
check "join ended failed" "$(su_sql "select state from admin_join_tokens where join_id = $JID")" failed
check "op without handler failed" "$(su_sql "select message from node_ops where op_id = $OID")" "operation remove_worker is not implemented"
order=$(a1 "sudo journalctl -u k8s-admin-join --since '$since' --no-pager -o cat" | grep -oE "join $JID: d0ghost|join $JID: failed|op $OID: failed" | tr '\n' ',')
check "order: join ran, join ended, then op" "$order" "join $JID: d0ghost,join $JID: failed,op $OID: failed,"
check "op claimed after the join ended" "$(su_sql "select (select updated_at from node_ops where op_id = $OID) >= (select updated_at from admin_join_tokens where join_id = $JID)")" t
check "admin1 re-run" "$(a1 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}')" changed=0
echo DONE
