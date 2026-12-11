#!/usr/bin/env bash
# J7 failover: three admin nodes joined. Worker 1 boots and joins, admin1 powers off, the cluster
# keeps working on admin2 and admin3, worker 2 joins, admin1 comes back as a replica, and a re-run
# of install.sh changes nothing on any node. Stops at the first failure. Every wait has a limit.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; S=testenv/.state; U=https://192.168.105.250:8443; C=/tmp/fcookie
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
# sql ADMIN_N QUERY: through the VIP with the backend DSN, never prompts.
sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c '. /etc/k8s-appliance/backend.env; psql -w -tA \"\$ADMIN_DSN\"'"; }
# susql ADMIN_N QUERY: as the Postgres superuser on the leader, through the VIP.
susql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d postgres'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Content-Type: application/json' "$@"; }
login() { api -o /dev/null -w '%{http_code}' -d '{"username":"admin","password":"testpass123"}' $U/api/login; }

# worker_flow ADMIN_N MAC [WORKER_N]: boot a worker, pre-config it through the API, wait for active and Ready.
worker_flow() {
  local a=$1 mac=$2 w=${3:-} id
  WORKER=$w WORKER_MAC=$mac $T worker | tail -1
  wait_until 900 "worker $mac discovered" "[ -n \"\$(sql $a \"select node_id from worker_node_mac_history where mac='$mac'\")\" ]"
  id=$(sql "$a" "select node_id from worker_node_mac_history where mac='$mac' limit 1" | tr -d '[:space:]')
  check "pre-config $mac" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"os":"alpine","mounts":[]}' $U/api/nodes/$id/pre-config)" 200
  check "reboot $mac" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$id/reboot)" 200
  wait_until 1200 "worker $mac active and Ready" "[ \"\$(sql $a \"select status || '|' || k8s_ready from worker_nodes where node_id='$id'\")\" = 'active|true' ]"
}

# STAGE=back resumes at the return of admin1.
if [ "${STAGE:-}" != back ]; then
echo "=== three admin nodes, worker 1"
check "admin UI login" "$(login)" 200
check "three voting etcd members" "$(vm 1 'sudo ETCDCTL_API=3 etcdctl --endpoints https://10.10.0.2:2379 --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key endpoint health --cluster 2>&1 | grep -c "is healthy"')" 3
worker_flow 1 52:54:00:00:03:01

echo "=== admin1 powered off"
echo system_powerdown | nc -U -w 2 $S/admin.mon >/dev/null 2>&1
wait_until 120 "admin1 stopped" "! kill -0 \$(cat $S/admin.pid)"
rm -f $S/admin.pid
wait_until 120 "internal VIP on admin2 or admin3" "vm 2 'ping -c1 -W1 10.10.0.1'"
leader=$(vm 2 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"][0])')
echo "new Patroni leader: $leader"
case "$leader" in admin2|admin3) echo "PASS replica promoted" ;; *) echo "FAIL leader $leader"; exit 1 ;; esac
check "internal VIP on the new leader" "$(vm ${leader#admin} 'ip -o -4 addr show | grep -c " 10.10.0.1/"')" 1
check "external VIP on admin2 (priority 140)" "$(vm 2 'ip -o -4 addr show | grep -c " 192.168.105.250/"')" 1
check "etcd quorum, 2 of 3 healthy" "$(vm 2 'sudo ETCDCTL_API=3 etcdctl --endpoints https://10.10.0.3:2379,https://10.10.0.4:2379 --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key endpoint health 2>&1 | grep -c "is healthy"')" 2
wait_until 120 "admin UI login on the external VIP" "[ \"\$(login)\" = 200 ]"
check "database writable through the VIP" "$(sql 2 'select pg_is_in_recovery()')" f
wait_until 300 "worker 1 still Ready" "[ \"\$(sql 2 \"select count(*) from worker_nodes where status='active' and k8s_ready\")\" = 1 ]"
worker_flow 2 52:54:00:00:03:02 2

fi
echo "=== admin1 back"
$T up | tail -1
# Patroni 3.0.2 lists a streaming replica as "running". The leader's pg_stat_replication is exact.
wait_until 600 "admin1 streams as a replica" "[ \"\$(susql 2 \"select state from pg_stat_replication where client_addr = '10.10.0.2'\")\" = streaming ]"
wait_until 120 "external VIP back on admin1" "vm 1 'ip -o -4 addr show | grep -q \" 192.168.105.250/\"'"
wait_until 300 "etcd 3 of 3 healthy" "[ \"\$(vm 1 'sudo ETCDCTL_API=3 etcdctl --endpoints https://10.10.0.2:2379 --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key endpoint health --cluster 2>&1 | grep -c \"is healthy\"')\" = 3 ]"
wait_until 300 "all admin and worker nodes Ready" "[ \"\$(vm 2 'sudo k3s kubectl get nodes --no-headers' | awk '\$2 != \"Ready\"' | wc -l | tr -d ' ')\" = 0 ]"

echo "=== re-run install.sh on every node"
for n in 1 2 3; do
  check "admin$n re-run" "$(vm $n 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -o "changed=[0-9]*  *unreachable=0  *failed=0"' | awk '{print $1}')" changed=0
done
echo DONE
