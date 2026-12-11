# Shared setup of the test scripts. Source it: . "$(dirname "$0")/lib.sh"
# It changes to the repository root and needs TEST_ADMIN_PASSWORD, the admin UI password of the test cluster.
: "${TEST_ADMIN_PASSWORD:?set TEST_ADMIN_PASSWORD to the admin password of the test cluster}"
export TEST_ADMIN_PASSWORD
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit 1
D=testenv/tests
T=testenv/testenv.sh; S=testenv/.state; U=https://192.168.105.250:8443; C=${C:-/tmp/testcookie}
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' "$@"; }
login() { api -o /dev/null -w '%{http_code}' -d "{\"username\":\"admin\",\"password\":\"$TEST_ADMIN_PASSWORD\"}" $U/api/login; }
rerun() { vm "$1" 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}'; }
copy_repo() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . \
  | vm "$1" 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'
ip_of() { su_sql "$2" "select host(internal_ip) from admin_nodes where node_id = 'admin$1'"; }
pidf() { [ "$1" = 1 ] && echo $S/admin.pid || echo $S/admin$1.pid; }
name() { [ "$1" = 1 ] && echo admin || echo admin$1; }
# kill N: hard power off, as a dead node.
kill_vm() { echo quit | nc -U -w 2 $S/$(name $1).mon >/dev/null 2>&1; sleep 3; rm -f $(pidf $1); }
wipe() { kill_vm $1; rm -f $S/$(name $1).qcow2 $S/$(name $1)-vars.fd; ADMIN=$1 ADMIN_MEM=3072 $T up | tail -1; copy_repo $1; }
# join N VIA: issue a join on the external VIP, run the wrapper on admin N, confirm, print the final state.
join() {
  su_sql $2 "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
  check "login" "$(login)" 200 >&2
  local cmd id st end=$((SECONDS + 2700))
  cmd=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
  id=$(su_sql $2 "select max(join_id) from admin_join_tokens")
  printf '%s\n' "cd /home/admin/repo && $cmd > /tmp/join.out 2>&1" | vm $1 'cat > /tmp/join-cmd.sh'
  vm $1 'sudo rm -f /tmp/join.out; sudo systemctl reset-failed join-test 2>/dev/null; sudo systemd-run --quiet --unit join-test --collect bash /tmp/join-cmd.sh'
  wait_until 120 "admin$1 request recorded" "[ \"\$(su_sql $2 'select state from admin_join_tokens where join_id = $id')\" = requested ]" >&2
  check "confirm admin$1" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$id/confirm)" 200 >&2
  until st=$(su_sql $2 "select state from admin_join_tokens where join_id = $id"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: join" >&2; exit 1; }; sleep 15
  done
  su_sql $2 "select message from admin_join_tokens where join_id = $id" | head -6 >&2
  echo "$st"
}
# remove NODE BODY VIA: request a removal on the external VIP, wait, print the final state.
remove() {
  check "login" "$(login)" 200 >&2
  local r op st end=$((SECONDS + 2700))
  r=$(api -X POST -d "$2" $U/api/admin-nodes/$1/remove)
  op=$(echo "$r" | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])') || { echo "FAIL request: $r" >&2; exit 1; }
  until st=$(su_sql $3 "select state from node_ops where op_id = $op"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: op $op" >&2; exit 1; }; sleep 15
  done
  su_sql $3 "select message from node_ops where op_id = $op" | head -6 >&2
  echo "$st"
}
force() { remove admin$1 "{\"force\": true, \"confirm\": \"admin$1 is powered off\"}" $2; }
members() { vm $1 "$E --endpoints https://$(ip_of $1 $1):2379 member list"; }
# gone N VIA: admin N is out of every member list and table.
gone() {
  check "admin$1 not in admin_nodes" "$(su_sql $2 "select count(*) from admin_nodes where node_id = 'admin$1'")" 0
  check "admin$1 not in etcd" "$(members $2 | grep -c ", admin$1,")" 0
  wait_until 120 "admin$1 not in Patroni" "[ \"\$(vm $2 'sudo patronictl -c /etc/patroni/config.yml list -f json' | grep -c '\"admin$1\"')\" = 0 ]"
  check "admin$1 not in k3s" "$(vm $2 "sudo k3s kubectl get node admin$1 --no-headers --ignore-not-found" | wc -l | tr -d ' ')" 0
  check "no per-node rows for admin$1" "$(su_sql $2 "select (select count(*) from config_data where scope = 'admin$1') + (select count(*) from config_apply_status where node_id = 'admin$1')")" 0
}
# whole VIA COUNT: every member list has COUNT entries and every etcd member is healthy.
whole() {
  check "$2 voting etcd members" "$(members $1 | grep -c ', false$')" $2
  check "$2 etcd members healthy" "$(vm $1 "$E --endpoints https://$(ip_of $1 $1):2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" $2
  wait_until 300 "$2 Patroni members running" "[ \"\$(vm $1 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin) if m[\"State\"] in (\"running\", \"streaming\")))')\" = $2 ]"
  wait_until 300 "$2 k3s nodes Ready" "[ \"\$(vm $1 'sudo k3s kubectl get nodes --no-headers' | awk '\$2 == \"Ready\"' | wc -l | tr -d ' ')\" = $2 ]"
  check "$2 admin_nodes rows" "$(su_sql $1 'select count(*) from admin_nodes')" $2
}

