#!/usr/bin/env bash
# D2: live admin node removal. Starts with admin1 to admin4 joined. Removes admin4 and rejoins it,
# removes admin4 again while it leads Patroni, then removes admin1 while it holds the external VIP.
# Stops at the first failure. Every wait has a limit. STAGE=leader or STAGE=admin1 resumes.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; S=testenv/.state; D=$S/scripts; U=https://192.168.105.250:8443; C=/tmp/d2cookie
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Content-Type: application/json' "$@"; }
login() { api -o /dev/null -w '%{http_code}' -d '{"username":"admin","password":"testpass123"}' $U/api/login; }
rerun() { vm "$1" 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}'; }
deploy() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . \
  | vm "$1" 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'; rerun "$1"; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'
leader() { vm "$1" 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"][0])'; }
# remove NODE VIA: request the removal on the external VIP, wait (45 min), print the final state.
# VIA is an admin node that stays, for the database reads.
remove() {
  check "login" "$(login)" 200 >&2
  local r op st end=$((SECONDS + 2700))
  r=$(api -X POST -d '{"force": false}' $U/api/admin-nodes/$1/remove)
  op=$(echo "$r" | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])') || { echo "FAIL request: $r" >&2; exit 1; }
  echo "op $op for $1, run by $(echo "$r" | python3 -c 'import json,sys; print(json.load(sys.stdin)["controller"])')" >&2
  until st=$(su_sql "$2" "select state from node_ops where op_id = $op"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: op $op" >&2; exit 1; }; sleep 15
  done
  su_sql "$2" "select message from node_ops where op_id = $op" | head -8 >&2
  echo "$st"
}
# removed_checks NODE IP VIA: the node holds nothing of the cluster any more.
removed_checks() {
  local n=${1#admin}
  check "$1 not in admin_nodes" "$(su_sql $3 "select count(*) from admin_nodes where node_id = '$1'")" 0
  check "$1 not in etcd" "$(vm $3 "$E --endpoints https://10.10.0.$(($3 + 1)):2379 member list" | grep -c "$2:2380")" 0
  check "$1 not in Patroni" "$(vm $3 'sudo patronictl -c /etc/patroni/config.yml list -f json' | grep -c "\"$1\"")" 0
  check "$1 not in k3s" "$(vm $3 "sudo k3s kubectl get node $1 --no-headers --ignore-not-found" | wc -l | tr -d ' ')" 0
  check "no per-node rows for $1" "$(su_sql $3 "select (select count(*) from config_data where scope = '$1') + (select count(*) from config_apply_status where node_id = '$1')")" 0
  check "$1 services stopped" "$(vm $n 'systemctl is-active etcd patroni keepalived kea-dhcp4-server k8s-admin-backend' | grep -c '^active')" 0
  check "$1 has no secrets" "$(vm $n 'sudo test -e /etc/k8s-appliance/secrets && echo yes || echo no')" no
  check "$1 has no appliance key line" "$(vm $n 'sudo grep -c from= /root/.ssh/authorized_keys 2>/dev/null || true' | head -1)" 0
  wait_until 60 "$1 released $2" "[ \"\$(vm $n 'ip -o -4 addr show' | grep -c ' $2/')\" = 0 ]"
}

if [ -z "${STAGE:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do d=$(deploy $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done

echo "=== remove admin4"
check "remove admin4" "$(remove admin4 1)" done
removed_checks admin4 10.10.0.5 1
check "three voting etcd members" "$(vm 1 "$E --endpoints https://10.10.0.2:2379 member list" | grep -c ', false$')" 3
check "three Patroni members" "$(vm 1 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" 3
check "three k3s nodes" "$(vm 1 'sudo k3s kubectl get nodes --no-headers' | wc -l | tr -d ' ')" 3
wait_until 120 "reconcilers ok on three nodes" "[ \"\$(su_sql 1 \"select count(*) from config_apply_status where status = 'ok'\")\" = 12 ]"
for n in 1 2 3; do check "admin$n re-run" "$(rerun $n)" changed=0; done

echo "=== admin4 joins again"
JOIN_ADMIN=4 $D/jointest.sh | grep -E "FAIL|DONE|PASS admin1 re-run" || exit 1
fi

if [ "${STAGE:-}" != admin1 ]; then
echo "=== remove admin4 while it leads Patroni"
[ "$(leader 1)" = admin4 ] || vm 1 "sudo patronictl -c /etc/patroni/config.yml switchover --leader $(leader 1) --candidate admin4 --force" | tail -1
wait_until 120 "admin4 leads" "[ \"\$(leader 1)\" = admin4 ]"
wait_until 60 "internal VIP on admin4" "vm 4 'ip -o -4 addr show | grep -q \" 10.10.0.1/\"'"
# Watch the internal VIP from admin2 every half second during the removal.
vm 2 'sudo systemctl reset-failed vipmon 2>/dev/null; sudo systemd-run --quiet --unit vipmon --collect sh -c "while :; do if ping -c1 -W1 10.10.0.1 >/dev/null 2>&1; then echo \$(date +%s.%N) ok; else echo \$(date +%s.%N) fail; fi; sleep 0.5; done > /tmp/vipmon"'
check "remove the leader admin4" "$(remove admin4 1)" done
vm 2 'sudo systemctl stop vipmon'
gap=$(vm 2 'cat /tmp/vipmon' | awk '$2 == "ok" { if (last && $1 - last > max) max = $1 - last; last = $1 } END { printf "%d", max }')
echo "longest gap between answers of the internal VIP: $gap s"
[ "$gap" -le 10 ] && echo "PASS internal VIP gap within 10 s" || { echo "FAIL internal VIP gap $gap s"; exit 1; }
check "new leader" "$([ "$(leader 1)" != admin4 ] && echo moved)" moved
check "login after the removal" "$(login)" 200
removed_checks admin4 10.10.0.5 1
for n in 1 2 3; do check "admin$n re-run" "$(rerun $n)" changed=0; done
fi

echo "=== remove admin1 while it holds the external VIP"
check "external VIP on admin1" "$(vm 1 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" 1
check "remove admin1" "$(remove admin1 2)" done
check "removal run by admin2" "$(su_sql 2 "select controller from node_ops where kind = 'remove_admin' and target = 'admin1' order by op_id desc limit 1")" admin2
removed_checks admin1 10.10.0.2 2
check "external VIP on admin2" "$(vm 2 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" 1
check "login on admin2" "$(login)" 200
check "two voting etcd members" "$(vm 2 "$E --endpoints https://10.10.0.3:2379 member list" | grep -c ', false$')" 2
for n in 2 3; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
