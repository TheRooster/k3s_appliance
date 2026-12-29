#!/usr/bin/env bash
# D1b: CA key on every admin node. Clean rebuild with admin1 to admin3, then admin1 powered off
# and a join of admin4 refused. admin1 comes back, admin3 leaves, and admin4 joins from admin2
# (which holds the external VIP). 3 admin VMs run at most. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
T=testenv/testenv.sh; S=testenv/.state; U=https://192.168.105.250:8443; C=/tmp/d1bcookie
# su_sql N QUERY: Postgres superuser through the internal VIP, from admin N.
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
cakey() { vm "$1" 'sudo sha256sum /etc/etcd/pki/ca.key' | awk '{print $1}'; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'

if [ "${STAGE:-}" != down ]; then
echo "=== clean rebuild, join admin2 and admin3"
# suite.sh starts admin1 and admin2 from clean disks and installs admin1 before this test.
# SKIP_BOOTSTRAP resumes with admin2 joined already: its checks count 2 members, so they stay out.
[ -n "${SKIP_BOOTSTRAP:-}" ] || JOIN_ADMIN=2 $D/jointest.sh | grep -E "FAIL|DONE" || exit 1
ADMIN=3 ADMIN_MEM=3072 $T up | tail -1
deploy >/dev/null
JOIN_ADMIN=3 $D/jointest.sh | grep -E "FAIL|DONE" || exit 1
K=$(cakey 1)
check "ca.key on admin2 identical" "$(cakey 2)" "$K"
check "ca.key on admin3 identical" "$(cakey 3)" "$K"
check "admin2 re-run" "$(rerun 2)" changed=0
check "admin3 re-run" "$(rerun 3)" changed=0

echo "=== admin1 powered off"
# A hard power off, as a dead node: an ACPI shutdown waits out service stop timeouts.
echo quit | nc -U -w 2 $S/admin.mon >/dev/null 2>&1
wait_until 120 "admin1 stopped" "! kill -0 \$(cat $S/admin.pid)"
rm -f $S/admin.pid
fi
# deploy_one N: copy the repo to admin N and run install.sh there.
deploy_one() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . \
  | vm "$1" 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'; rerun "$1"; }
# join4: issue a join on the external VIP, run the wrapper on admin4, confirm, print the final state.
join4() {
  su_sql 2 "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
  check "login on the external VIP" "$(api -o /dev/null -w '%{http_code}' -d "{\"username\":\"admin\",\"password\":\"$TEST_ADMIN_PASSWORD\"}" $U/api/login)" 200 >&2
  CMD=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
  check "command names admin2 as peer" "$(echo "$CMD" | grep -o -- "--peer [0-9.]*")" "--peer 10.10.0.3" >&2
  ID=$(su_sql 2 "select max(join_id) from admin_join_tokens")
  check "controller admin2" "$(su_sql 2 "select controller from admin_join_tokens where join_id = $ID")" admin2 >&2
  printf '%s\n' "cd /home/admin/repo && $CMD > /tmp/join.out 2>&1" | vm 4 'cat > /tmp/join-cmd.sh'
  vm 4 'sudo rm -f /tmp/join.out; sudo systemctl reset-failed join-test 2>/dev/null; sudo systemd-run --quiet --unit join-test --collect bash /tmp/join-cmd.sh'
  wait_until 120 "request recorded" "[ \"\$(su_sql 2 'select state from admin_join_tokens where join_id = $ID')\" = requested ]" >&2
  check "confirm" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$ID/confirm)" 200 >&2
  local end=$((SECONDS + 2700)) st
  until st=$(su_sql 2 "select state from admin_join_tokens where join_id = $ID"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: join" >&2; exit 1; }; sleep 15
  done
  su_sql 2 "select message from admin_join_tokens where join_id = $ID" | head -6 >&2
  echo "$st"
}
members() { vm 2 "$E --endpoints https://10.10.0.3:2379 member list"; }

if [ "${STAGE:-}" != join ]; then
echo "=== admin1 down: a join is refused"
wait_until 120 "external VIP on admin2" "vm 2 'ip -o -4 addr show | grep -q \" 192.168.105.250/\"'"
wait_until 120 "internal VIP answers" "vm 2 'ping -c1 -W1 10.10.0.1'"
for n in 2 3; do d=$(deploy_one $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin2 re-run with admin1 down" "$(rerun 2)" changed=0
ADMIN=4 ADMIN_MEM=3072 $T up | tail -1
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | vm 4 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'
check "join with admin1 down refused" "$(join4)" failed
check "refusal names the down member" "$(su_sql 2 "select message like '%member is down: https://10.10.0.2:2379%Nothing was changed%' from admin_join_tokens where join_id = (select max(join_id) from admin_join_tokens)")" t
check "no learner added" "$(members | grep -c 10.10.0.5)" 0
# admin4 joins again later from a clean disk. Powered off now, admin1 can come back as the third VM.
off_admin 4

echo "=== admin1 back"
$T up | tail -1
wait_until 600 "admin1 etcd healthy" "vm 1 \"$E --endpoints https://10.10.0.2:2379 endpoint health\""
a1=$(deploy_one 1); echo "admin1 deploy: $a1"; [ -n "$a1" ] || { echo "FAIL admin1 deploy"; exit 1; }
check "admin1 re-run" "$(rerun 1)" changed=0
fi

echo "=== admin3 removed, admin4 wiped, keepalived stopped on admin1, join from admin2"
# A dead member refuses every join, so admin3 leaves through a live removal before its VM goes.
if [ "$(su_sql 2 "select count(*) from admin_nodes where node_id = 'admin3'")" = 1 ]; then
  check "remove admin3" "$(remove admin3 '{"force": false}' 2)" done
fi
off_admin 3
off_admin 4
ADMIN=4 ADMIN_MEM=3072 $T up | tail -1
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | vm 4 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'
vm 1 'sudo systemctl stop keepalived'
wait_until 120 "external VIP on admin2" "vm 2 'ip -o -4 addr show | grep -q \" 192.168.105.250/\"'"
wait_until 120 "internal VIP answers" "vm 2 'ping -c1 -W1 10.10.0.1'"
check "join from admin2" "$(join4)" done
check "ca.key on admin4 identical" "$(cakey 4)" "$(cakey 1)"
check "three voting members" "$(members | grep -c ', false$')" 3
check "three members healthy" "$(vm 2 "$E --endpoints https://10.10.0.3:2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" 3
wait_until 300 "admin4 k3s Ready" "[ \"\$(vm 2 'sudo k3s kubectl get node admin4 --no-headers' | awk '{print \$2}')\" = Ready ]"
wait_until 300 "two replicas streaming" "[ \"\$(su_sql 2 \"select count(*) from pg_stat_replication where state = 'streaming'\")\" = 2 ]"
vm 1 'sudo systemctl start keepalived'
wait_until 120 "external VIP back on admin1" "vm 1 'ip -o -4 addr show | grep -q \" 192.168.105.250/\"'"
rerun_all
echo DONE
