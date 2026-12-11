#!/usr/bin/env bash
# J0 acceptance: admin1 installed, admin2 running. Internal reach, then a worker join with both VMs up.
set -u
. "$(dirname "$0")/lib.sh"
T=testenv/testenv.sh; U=https://192.168.105.250:8443
vm() { $T ssh "$@" 2>/dev/null; }
api() { vm "curl -sk -b /tmp/c -c /tmp/c -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' $*"; }
wait_for() { local n=$1 d=$2; shift 2
  for _ in $(seq $((n / 10))); do eval "$@" >/dev/null 2>&1 && { echo "ok: $d"; return 0; }; sleep 10; done
  echo "TIMEOUT: $d"; return 1; }
ADMIN=2 $T ssh 'sudo ip addr replace 10.10.0.3/24 dev enp0s2; sudo ip link set enp0s2 up; ping -c2 -W2 10.10.0.2 | grep -o "[0-9]* received"; ping -c2 -W2 192.168.105.11 | grep -o "[0-9]* received"; curl -sk -o /dev/null -w "admin2 to VIP %{http_code}\n" https://192.168.105.250:8443/ui/'
vm 'ping -c2 -W2 10.10.0.3 | grep -o "[0-9]* received"'
api "-o /dev/null -w 'login %{http_code}\n' -d '{\"username\":\"admin\",\"password\":\"$TEST_ADMIN_PASSWORD\"}' $U/api/login"
mac=52:54:00:00:03:01
WORKER_MAC=$mac $T worker | tail -1
wait_for 600 "discovery" "vm \"sudo -u postgres psql -d kea -tAc \\\"select node_id from worker_node_mac_history where mac='$mac'\\\"\" | grep -q ."
id=$(vm "sudo -u postgres psql -d kea -tAc \"select node_id from worker_node_mac_history where mac='$mac' limit 1\"" | tr -d '[:space:]')
api "-o /dev/null -w 'pre-config %{http_code}\n' -X PUT -d '{\"os\":\"alpine\",\"mounts\":[]}' $U/api/nodes/$id/pre-config"
api "-o /dev/null -w 'reboot %{http_code}\n' -X POST $U/api/nodes/$id/reboot"
wait_for 900 "worker active and Ready" "vm \"sudo -u postgres psql -d kea -tAc \\\"select status, k8s_ready from worker_nodes where node_id='$id'\\\"\" | grep -qx 'active|t'"
vm 'sudo k3s kubectl get nodes --no-headers'
ADMIN=2 $T ssh 'sudo ip addr del 10.10.0.3/24 dev enp0s2'
echo DONE
