#!/usr/bin/env bash
# D1b: CA key on every admin node. Clean rebuild with admin1 to admin3, then admin1 powered off
# and admin4 joined from admin2 (which holds the external VIP). Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; S=testenv/.state; D=$S/scripts; U=https://192.168.105.250:8443; C=/tmp/d1bcookie
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
# su_sql N QUERY: Postgres superuser through the internal VIP, from admin N.
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Content-Type: application/json' "$@"; }
rerun() { vm "$1" 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}'; }
cakey() { vm "$1" 'sudo sha256sum /etc/etcd/pki/ca.key' | awk '{print $1}'; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'

if [ "${STAGE:-}" != down ]; then
echo "=== clean rebuild, join admin2 and admin3"
[ -n "${SKIP_BOOTSTRAP:-}" ] || $D/bootstrap.sh || exit 1
# SKIP_BOOTSTRAP resumes with admin2 joined already: its checks count 2 members, so they stay out.
[ -n "${SKIP_BOOTSTRAP:-}" ] || JOIN_ADMIN=2 $D/jointest.sh | grep -E "FAIL|DONE" || exit 1
ADMIN=3 ADMIN_MEM=3072 $T up | tail -1
$D/update.sh >/dev/null || exit 1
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
# deploy N: copy the repo to admin N and run install.sh there.
deploy() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . \
  | vm "$1" 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'; rerun "$1"; }
# join4: issue a join on the external VIP, run the wrapper on admin4, confirm, print the final state.
join4() {
  su_sql 2 "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
  check "login on the external VIP" "$(api -o /dev/null -w '%{http_code}' -d '{"username":"admin","password":"testpass123"}' $U/api/login)" 200 >&2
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
for n in 2 3; do d=$(deploy $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin2 re-run with admin1 down" "$(rerun 2)" changed=0
ADMIN=4 ADMIN_MEM=3072 $T up | tail -1
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | vm 4 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'
check "join with admin1 down refused" "$(join4)" failed
check "refusal names the down member" "$(su_sql 2 "select message like '%member is down: https://10.10.0.2:2379%Nothing was changed%' from admin_join_tokens where join_id = (select max(join_id) from admin_join_tokens)")" t
check "no learner added" "$(members | grep -c 10.10.0.5)" 0

echo "=== admin1 back"
$T up | tail -1
wait_until 600 "admin1 etcd healthy" "vm 1 \"$E --endpoints https://10.10.0.2:2379 endpoint health\""
a1=$(deploy 1); echo "admin1 deploy: $a1"; [ -n "$a1" ] || { echo "FAIL admin1 deploy"; exit 1; }
check "admin1 re-run" "$(rerun 1)" changed=0
fi

echo "=== admin4 wiped, keepalived stopped on admin1, join from admin2"
echo quit | nc -U -w 2 $S/admin4.mon >/dev/null 2>&1; sleep 3
rm -f $S/admin4.pid $S/admin4.qcow2 $S/admin4-vars.fd
ADMIN=4 ADMIN_MEM=3072 $T up | tail -1
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | vm 4 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'
vm 1 'sudo systemctl stop keepalived'
wait_until 120 "external VIP on admin2" "vm 2 'ip -o -4 addr show | grep -q \" 192.168.105.250/\"'"
wait_until 120 "internal VIP answers" "vm 2 'ping -c1 -W1 10.10.0.1'"
check "join from admin2" "$(join4)" done
check "ca.key on admin4 identical" "$(cakey 4)" "$(cakey 1)"
check "four voting members" "$(members | grep -c ', false$')" 4
check "four members healthy" "$(vm 2 "$E --endpoints https://10.10.0.3:2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" 4
wait_until 300 "admin4 k3s Ready" "[ \"\$(vm 2 'sudo k3s kubectl get node admin4 --no-headers' | awk '{print \$2}')\" = Ready ]"
wait_until 300 "three replicas streaming" "[ \"\$(su_sql 2 \"select count(*) from pg_stat_replication where state = 'streaming'\")\" = 3 ]"
vm 1 'sudo systemctl start keepalived'
wait_until 120 "external VIP back on admin1" "vm 1 'ip -o -4 addr show | grep -q \" 192.168.105.250/\"'"
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
