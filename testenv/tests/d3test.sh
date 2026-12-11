#!/usr/bin/env bash
# D3: forced removal of a dead admin node. Starts with admin2 and admin3 joined, admin1 and admin4
# removed. Refusal checks, rejoin admin1 and admin4, kill admin3 and force-remove it, wipe and rejoin
# it, then kill the external VIP holder and force-remove it from the node that took the VIP, wipe
# and rejoin it from there. Stops at the first failure. STAGE=c, d or e resumes.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; S=testenv/.state; U=https://192.168.105.250:8443; C=/tmp/d3cookie
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Content-Type: application/json' "$@"; }
login() { api -o /dev/null -w '%{http_code}' -d '{"username":"admin","password":"testpass123"}' $U/api/login; }
rerun() { vm "$1" 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}'; }
copy_repo() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . \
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

if [ -z "${STAGE:-}" ]; then
echo "=== deploy to admin2 and admin3, refusals"
for n in 2 3; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "login" "$(login)" 200
check "force without the confirmation text" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{"force": true, "confirm": "yes"}' $U/api/admin-nodes/admin3/remove)" 400
check "force on a node that answers SSH" "$(force 3 2)" failed
check "refusal says it is not dead" "$(su_sql 2 "select message like '%answers on%not dead%' from node_ops order by op_id desc limit 1")" t
whole 2 2

echo "=== rejoin admin1 and admin4"
for n in 1 4; do copy_repo $n; check "join admin$n" "$(join $n 2)" done; done
whole 2 4
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
fi

if [ -z "${STAGE:-}" ] || [ "$STAGE" = c ]; then
echo "=== admin3 dies, forced removal"
kill_vm 3
wait_until 120 "internal VIP answers" "vm 2 'ping -c1 -W1 10.10.0.1'"
check "force-remove admin3" "$(force 3 2)" done
gone 3 2
whole 2 3
for n in 1 2 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
fi

if [ -z "${STAGE:-}" ] || [ "$STAGE" = c ] || [ "$STAGE" = d ]; then
echo "=== admin3 wiped, joins again"
wipe 3
check "join admin3" "$(join 3 2)" done
whole 2 4
fi

echo "=== the external VIP holder dies, forced removal from the node that took the VIP"
H=""; for n in 1 2 3 4; do [ "$(vm $n 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" = 1 ] && H=$n; done
[ -n "$H" ] || { echo "FAIL no external VIP holder"; exit 1; }
echo "external VIP on admin$H"
kill_vm $H
G=""; end=$((SECONDS + 120))
until [ -n "$G" ]; do
  for n in 1 2 3 4; do [ $n = $H ] && continue; [ "$(vm $n 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" = 1 ] && G=$n; done
  [ $SECONDS -lt $end ] || { echo "FAIL external VIP did not move"; exit 1; }; sleep 5
done
echo "PASS external VIP moved to admin$G"
wait_until 120 "internal VIP answers" "vm $G 'ping -c1 -W1 10.10.0.1'"
check "force-remove admin$H" "$(force $H $G)" done
check "run by admin$G" "$(su_sql $G "select controller from node_ops order by op_id desc limit 1")" admin$G
gone $H $G
whole $G 3
wipe $H
check "join admin$H from admin$G" "$(join $H $G)" done
check "controller of that join" "$(su_sql $G "select controller from admin_join_tokens order by join_id desc limit 1")" admin$G
whole $G 4
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
