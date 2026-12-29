#!/usr/bin/env bash
# D1b: CA key on every admin node, and joins with a member down. Runs on the 3 admin nodes that
# d4test leaves. admin P holds the external VIP and powers off, admin Q takes the VIP, and a join of
# admin4 is refused. P comes back, the third node R leaves, and admin4 joins from Q while keepalived
# is stopped on P. 3 admin VMs run at most. Stops at the first failure. STAGE=down or STAGE=join with
# P=N Q=N resumes.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
T=testenv/testenv.sh; S=testenv/.state; U=https://192.168.105.250:8443; C=/tmp/d1bcookie
# su_sql N QUERY: Postgres superuser through the internal VIP, from admin N.
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
cakey() { vm "$1" 'sudo sha256sum /etc/etcd/pki/ca.key' | awk '{print $1}'; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'

# leader N: the Patroni leader, as admin N sees it.
leader() { vm "$1" 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"][0])'; }
# vip_on N: admin N holds the external VIP.
vip_on() { [ "$(vm $1 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" = 1 ]; }
# join4: issue a join on the external VIP, run the wrapper on admin4, confirm, print the final state.
join4() {
  su_sql $Q "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
  check "login on the external VIP" "$(login)" 200 >&2
  CMD=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
  check "command names admin$Q as peer" "$(echo "$CMD" | grep -o -- "--peer [0-9.]*")" "--peer $QIP" >&2
  ID=$(su_sql $Q "select max(join_id) from admin_join_tokens")
  check "controller admin$Q" "$(su_sql $Q "select controller from admin_join_tokens where join_id = $ID")" admin$Q >&2
  printf '%s\n' "cd /home/admin/repo && $CMD > /tmp/join.out 2>&1" | vm 4 'cat > /tmp/join-cmd.sh'
  vm 4 'sudo rm -f /tmp/join.out; sudo systemctl reset-failed join-test 2>/dev/null; sudo systemd-run --quiet --unit join-test --collect bash /tmp/join-cmd.sh'
  wait_until 120 "request recorded" "[ \"\$(su_sql $Q 'select state from admin_join_tokens where join_id = $ID')\" = requested ]" >&2
  check "confirm" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$ID/confirm)" 200 >&2
  local end=$((SECONDS + 2700)) st
  until st=$(su_sql $Q "select state from admin_join_tokens where join_id = $ID"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: join" >&2; exit 1; }; sleep 15
  done
  su_sql $Q "select message from admin_join_tokens where join_id = $ID" | head -6 >&2
  echo "$st"
}
members() { vm $Q "$E --endpoints https://$QIP:2379 member list"; }

if [ -z "${STAGE:-}" ]; then
echo "=== CA key on every admin node"
check "admin1 to admin3 running" "$(admins | tr -d '\n')" 123
wait_until 120 "one external VIP holder" "[ \"\$(for n in 1 2 3; do vip_on \$n && echo \$n; done | wc -l | tr -d ' ')\" = 1 ]"
P=""; for n in 1 2 3; do vip_on $n && P=$n; done
echo "external VIP on admin$P"
K=$(cakey $P)
for n in 1 2 3; do [ $n = $P ] || check "ca.key on admin$n identical" "$(cakey $n)" "$K"; done
PIP=$(ip_of $P $P)

echo "=== admin$P powered off"
# A hard power off, as a dead node: an ACPI shutdown waits out service stop timeouts.
echo quit | nc -U -w 2 $S/$(name $P).mon >/dev/null 2>&1
wait_until 120 "admin$P stopped" "! kill -0 \$(cat $(pidf $P))"
rm -f $(pidf $P)
Q=""; end=$((SECONDS + 120))
until [ -n "$Q" ]; do
  for n in 1 2 3; do [ $n = $P ] && continue; vip_on $n && Q=$n; done
  [ $SECONDS -lt $end ] || { echo "FAIL external VIP did not move"; exit 1; }; sleep 5
done
echo "PASS external VIP moved to admin$Q"
fi
: "${P:?P is the node that held the external VIP}" "${Q:?Q is the node that took it}"
R=""; for n in 1 2 3; do [ $n = $P ] || [ $n = $Q ] || R=$n; done
# The database answers through the internal VIP, which moves while the Patroni leader changes.
wait_until 120 "address of admin$Q" "[ -n \"\$(ip_of $Q $Q)\" ]"
QIP=$(ip_of $Q $Q)

if [ "${STAGE:-}" != join ]; then
echo "=== admin$P down: a join is refused"
wait_until 120 "internal VIP answers" "vm $Q 'ping -c1 -W1 10.10.0.1'"
[ -n "${PIP:-}" ] || PIP=$(su_sql $Q "select host(internal_ip) from admin_nodes where node_id = 'admin$P'")
check "admin$Q re-run with admin$P down" "$(rerun $Q)" changed=0
ADMIN=4 ADMIN_MEM=3072 $T up | tail -1
copy_repo 4
check "join with admin$P down refused" "$(join4)" failed
check "refusal names the down member" "$(su_sql $Q "select message like '%member is down: https://$PIP:2379%Nothing was changed%' from admin_join_tokens where join_id = (select max(join_id) from admin_join_tokens)")" t
check "no learner added" "$(members | grep -c ', true$')" 0
# admin4 joins again later from a clean disk. Powered off now, admin$P can come back as the third VM.
off_admin 4

echo "=== admin$P back"
ADMIN=$P ADMIN_MEM=$([ $P = 1 ] && echo 4096 || echo 3072) $T up | tail -1
wait_until 600 "admin$P etcd healthy" "vm $P \"$E --endpoints https://$PIP:2379 endpoint health\""
fi

echo "=== admin$R removed, admin4 from a clean disk, keepalived stopped on admin$P, join from admin$Q"
# A dead member refuses every join, so admin$R leaves through a live removal before its VM goes.
if [ "$(su_sql $Q "select count(*) from admin_nodes where node_id = 'admin$R'")" = 1 ]; then
  check "remove admin$R" "$(remove admin$R '{"force": false}' $Q)" done
fi
off_admin $R
off_admin 4
ADMIN=4 ADMIN_MEM=3072 $T up | tail -1
copy_repo 4
# The internal VIP follows the Patroni leader, so the leader must not be the node whose keepalived stops.
[ "$(leader $Q)" = admin$Q ] || vm $Q "sudo patronictl -c /etc/patroni/config.yml switchover --leader $(leader $Q) --candidate admin$Q --force" | tail -1
wait_until 120 "admin$Q leads Patroni" "[ \"\$(leader $Q)\" = admin$Q ]"
vm $P 'sudo systemctl stop keepalived'
wait_until 120 "external VIP on admin$Q" "vip_on $Q"
wait_until 120 "internal VIP answers" "vm $Q 'ping -c1 -W1 10.10.0.1'"
check "join from admin$Q" "$(join4)" done
check "ca.key on admin4 identical" "$(cakey 4)" "$(cakey $P)"
check "three voting members" "$(members | grep -c ', false$')" 3
check "three members healthy" "$(vm $Q "$E --endpoints https://$QIP:2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" 3
wait_until 300 "admin4 k3s Ready" "[ \"\$(vm $Q 'sudo k3s kubectl get node admin4 --no-headers' | awk '{print \$2}')\" = Ready ]"
wait_until 300 "two replicas streaming" "[ \"\$(su_sql $Q \"select count(*) from pg_stat_replication where state = 'streaming'\")\" = 2 ]"
vm $P 'sudo systemctl start keepalived'
wait_until 120 "external VIP back on admin$P" "vip_on $P"
rerun_all
echo DONE
