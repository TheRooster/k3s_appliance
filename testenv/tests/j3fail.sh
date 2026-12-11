#!/usr/bin/env bash
# J3: a joiner whose etcd cannot sync fails the join and leaves the cluster healthy. The same
# token then retries after the cause is gone, and the join completes. Joins admin4.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; U=https://192.168.105.250:8443; C=/tmp/j3cookie
a1() { $T ssh "$@" 2>/dev/null; }
a4() { ADMIN=4 $T ssh "$@" 2>/dev/null; }
psql1() { printf '%s\n' "$1" | a1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk -b $C -c $C -H 'Content-Type: application/json' "$@"; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'

# run_join ID: start the wrapper, confirm, wait for done or failed (limit 30 min), print the state.
run_join() {
  a4 'sudo rm -f /tmp/join.out; sudo systemctl reset-failed join-test 2>/dev/null; sudo systemd-run --quiet --unit join-test --collect bash /tmp/join-cmd.sh'
  local end=$((SECONDS + 60))
  until [ "$(psql1 "select state from admin_join_tokens where join_id=$1")" = requested ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: request"; a4 'cat /tmp/join.out'; exit 1; }; sleep 2
  done
  check "confirm" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$1/confirm)" 200
  end=$((SECONDS + 1800))
  while :; do
    st=$(psql1 "select state from admin_join_tokens where join_id=$1")
    case "$st" in done|failed) echo "$st"; return ;; esac
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: join"; exit 1; }; sleep 15
  done
}

psql1 "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
api -o /dev/null -d '{"username":"admin","password":"testpass123"}' $U/api/login
CMD=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
ID=$(psql1 "select max(join_id) from admin_join_tokens")
check "reserved address" "$(echo "$CMD" | grep -o -- "--address [0-9./]*")" "--address 10.10.0.5/24"
printf '%s\n' "cd /home/admin/repo && $CMD > /tmp/join.out 2>&1" | a4 'cat > /tmp/join-cmd.sh'

# The learner can never sync: etcd peer traffic to and from admin4 is dropped. etcd opens peer
# streams from both sides, so one direction alone does not stop the sync.
a4 'sudo iptables -I INPUT -p tcp --dport 2380 -j DROP; sudo iptables -I OUTPUT -p tcp --dport 2380 -j DROP'
check "first join fails" "$(run_join $ID | tail -1)" failed
psql1 "select message from admin_join_tokens where join_id=$ID" | head -3
check "voting members healthy" "$(a1 "$E --endpoints https://10.10.0.2:2379,https://10.10.0.3:2379,https://10.10.0.4:2379 endpoint health 2>&1" | grep -c 'is healthy')" 3
check "admin4 is a learner" "$(a1 "$E --endpoints https://10.10.0.2:2379 member list" | grep -c '10.10.0.5:2380.*true$')" 1
check "k3s API works" "$(a1 'sudo k3s kubectl get nodes --no-headers | wc -l' | tr -d ' ')" 3
check "admin_nodes has 3 rows" "$(psql1 'select count(*) from admin_nodes')" 3
check "admin1 re-run with a learner left over" "$(a1 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}')" changed=0

a4 'sudo iptables -D INPUT -p tcp --dport 2380 -j DROP; sudo iptables -D OUTPUT -p tcp --dport 2380 -j DROP'
check "retry with the same token" "$(run_join $ID | tail -1)" done
check "four voting members" "$(a1 "$E --endpoints https://10.10.0.2:2379 member list" | grep -c 'started.*false$')" 4
echo DONE
