#!/usr/bin/env bash
# Real join of admin N (default 2) into the cluster of admin1 (join path plan J2 to J6).
# Needs: admin1 installed, admin N running with no install. The repo is copied to admin N.
# Stops at the first failed check. Every wait has a limit.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
N=${JOIN_ADMIN:-2}; ADDR=10.10.0.$((N + 1)); HOST=admin$N
T=testenv/testenv.sh; U=https://192.168.105.250:8443; C=/tmp/jcookie
a1() { $T ssh "$@" 2>/dev/null; }
aN() { ADMIN=$N $T ssh "$@" 2>/dev/null; }
# Through the internal VIP: the local Postgres may be a read-only replica.
psql1() { printf '%s\n' "$1" | a1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
# susql QUERY: as the Postgres superuser on the leader, through the VIP, from admin1.
susql() { printf '%s\n' "$1" | a1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d postgres'"; }
replicas_streaming() { [ "$(susql "select count(*) from pg_stat_replication where state = 'streaming'")" = "$((N - 1))" ]; }
api() { curl -sk -b $C -c $C -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' "$@"; }
# wait_until SECONDS DESCRIPTION COMMAND: poll every 10 s, fail at the limit.
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done; echo "PASS $d"; }

if [ -n "$(psql1 "select 1 from admin_nodes where node_id='$HOST'")" ]; then
  echo "SKIP join: $HOST is already an admin node, checks only"
else
# Earlier test tokens would hold their reserved addresses until they expire.
psql1 "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
api -o /dev/null -d "{\"username\":\"admin\",\"password\":\"$TEST_ADMIN_PASSWORD\"}" $U/api/login
CMD=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
ID=$(psql1 "select max(join_id) from admin_join_tokens")
check "reserved address" "$(echo "$CMD" | grep -o -- "--address [0-9./]*")" "--address $ADDR/24"

# The join runs the installer from the joiner's copy of the repo.
copy_repo $N
printf '%s\n' "cd /home/admin/repo && $CMD > /tmp/join.out 2>&1" | aN 'cat > /tmp/join-cmd.sh'
aN 'sudo rm -f /tmp/join.out; sudo systemctl reset-failed join-test 2>/dev/null; sudo systemd-run --quiet --unit join-test --collect bash /tmp/join-cmd.sh'
end=$((SECONDS + 60))
until [ "$(psql1 "select state from admin_join_tokens where join_id=$ID")" = requested ]; do
  aN 'systemctl is-active --quiet join-test' || { echo "FAIL wrapper exited:"; aN 'cat /tmp/join.out'; exit 1; }
  [ $SECONDS -lt $end ] || { echo "FAIL timeout: request"; exit 1; }; sleep 2
done
echo "PASS request recorded"
[ "$N" = 2 ] && check "two-member warning" "$(aN 'grep -c "2-member etcd" /tmp/join.out')" 1
check "confirm" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$ID/confirm)" 200

echo "waiting for the join (limit 45 min)"
end=$((SECONDS + 2700)); last=""
while :; do
  row=$(psql1 "select state || ' | ' || coalesce(progress, '') from admin_join_tokens where join_id=$ID")
  [ "$row" != "$last" ] && { echo "  $(date +%T) $row"; last=$row; }
  case "$row" in
    done*) break ;;
    failed*) echo "FAIL join failed:"; psql1 "select message from admin_join_tokens where join_id=$ID"; exit 1 ;;
  esac
  [ $SECONDS -lt $end ] || { echo "FAIL timeout: join"; exit 1; }
  sleep 15
done
wait_until 60 "wrapper finished" "! aN 'systemctl is-active --quiet join-test'"
check "wrapper reported success" "$(aN 'grep -c "join finished" /tmp/join.out')" 1

fi
E='sudo ETCDCTL_API=3 etcdctl --endpoints https://10.10.0.2:2379 --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'
check "admin_nodes row" "$(psql1 "select host(internal_ip) || ' ' || vrrp_priority from admin_nodes where node_id='$HOST'")" "$ADDR $((150 - 10 * (N - 1)))"
check "etcd voting members" "$(a1 "$E member list -w json" | python3 -c 'import json,sys; m=json.load(sys.stdin)["members"]; print(len([x for x in m if x.get("name") and not x.get("isLearner")]))')" "$N"
check "etcd cluster health" "$(a1 "$E endpoint health --cluster 2>&1 | grep -c 'is healthy'")" "$N"
wait_until 300 "patroni replicas streaming" replicas_streaming
wait_until 300 "k3s nodes Ready" "[ \"\$(a1 'sudo k3s kubectl get nodes --no-headers' | awk '\$2 == \"Ready\"' | wc -l | tr -d ' ')\" -ge $N ]"
check "$HOST taint" "$(a1 "sudo k3s kubectl get node $HOST -o jsonpath={.spec.taints[*].effect}")" NoSchedule
wait_until 300 "reconcilers ok on $HOST" "[ \"\$(psql1 \"select count(*) from config_apply_status where node_id='$HOST' and status='ok'\")\" = 4 ]"
check "secrets identical" "$(aN 'sudo sh -c "cd /etc/k8s-appliance/secrets && sha256sum * | sha256sum"')" "$(a1 'sudo sh -c "cd /etc/k8s-appliance/secrets && sha256sum * | sha256sum"')"
check "CA key identical (deprovision plan D1b)" "$(aN 'sudo sha256sum /etc/etcd/pki/ca.key')" "$(a1 'sudo sha256sum /etc/etcd/pki/ca.key')"
check "admin UI cert identical" "$(aN 'sha256sum < /etc/k8s-appliance/tls/admin-ui.crt')" "$(a1 'sha256sum < /etc/k8s-appliance/tls/admin-ui.crt')"
V=$(su_sql 1 "select max(version) from worker_images where name = 'alpine' and created_by = 'installer'")
for f in images/alpine/$V/x86_64/vmlinuz-virt images/alpine/$V/x86_64/apkovl.tar.gz alpine/x86_64/vmlinuz-virt; do
  check "identical $f" "$(aN "curl -s http://$ADDR/ipxe/$f | sha256sum")" "$(a1 "curl -s http://10.10.0.2/ipxe/$f | sha256sum")"
done
check "boot.ipxe differs only by address" "$(aN "curl -s http://$ADDR/ipxe/boot.ipxe" | sed "s/$ADDR/X/g" | sha256sum)" "$(a1 'curl -s http://10.10.0.2/ipxe/boot.ipxe' | sed 's/10.10.0.2/X/g' | sha256sum)"
L=$(a1 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"][0])')
check "internal VIP on the Patroni leader $L" "$(ADMIN=${L#admin} $T ssh 'ip -o -4 addr show | grep -c " 10.10.0.1/"' 2>/dev/null)" 1
check "external VIP on admin1" "$(a1 'ip -o -4 addr show | grep -c " 192.168.105.250/"')" 1
check "admin1 re-run after the join" "$(a1 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}')" changed=0
echo DONE
