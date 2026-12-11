#!/usr/bin/env bash
# Host side. Clean install with A6, reruns, then the Task 19 worker tests.
set -u
. "$(dirname "$0")/lib.sh"
T=testenv/testenv.sh; ST=testenv/.state
vm() { $T ssh "$@" 2>/dev/null; }
api() { vm "curl -sk -b /tmp/c -c /tmp/c -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' $*"; }
wait_for() { # wait_for SECONDS DESCRIPTION COMMAND
  local n=$1 d=$2; shift 2
  for _ in $(seq $((n / 10))); do eval "$@" >/dev/null 2>&1 && { echo "ok: $d"; return 0; }; sleep 10; done
  echo "TIMEOUT: $d"; return 1
}
$T down >/dev/null 2>&1; rm -f $ST/admin.qcow2 $ST/admin-vars.fd
$T up 2>&1 | tail -1
COPYFILE_DISABLE=1 tar --no-xattrs --exclude testenv/.state --exclude .git -czf - . | vm 'mkdir -p ~/repo && tar -xzf - -C ~/repo 2>/dev/null'
vm 'umask 077 && printf "CIDR=10.10.0.0/24\nEXTERNAL_VIP=10.0.2.100\nADMIN_USER=admin\nADMIN_PASSWORD='"$TEST_ADMIN_PASSWORD"'\nHA_POSTURE=single\nALPINE_ARCHES=x86_64\nALPINE_FLAVOR=virt\nALPINE_KERNEL_ARGS=console=ttyS0\n" > ~/install.conf'
vm 'cd ~/repo && umask 077 && time sudo bash installer/install.sh --config ~/install.conf --non-interactive 2>&1 | grep -v Ignoring | tail -6; echo rc=${PIPESTATUS[0]}'
vm 'cd ~/repo && for i in 1 2; do sudo bash installer/install.sh --config ~/install.conf --non-interactive 2>&1 | grep -A1 RECAP | tail -1; done'
vm 'systemctl is-active k8s-node-sync k8s-admin-backend; ls /srv/ipxe /srv/ipxe/alpine /srv/ipxe/alpine/x86_64'
api "-o /dev/null -w 'login %{http_code}\n' -d '{\"username\":\"admin\",\"password\":\"$TEST_ADMIN_PASSWORD\"}' https://10.0.2.100:8443/api/login"

join() { # join MAC
  local mac=$1 id
  WORKER_MAC=$mac $T worker 2>&1 | tail -1
  wait_for 600 "discovery of $mac" "vm \"sudo -u postgres psql -d kea -tAc \\\"select node_id from worker_node_mac_history where mac='$mac'\\\"\" | grep -q ."
  id=$(vm "sudo -u postgres psql -d kea -tAc \"select node_id from worker_node_mac_history where mac='$mac' limit 1\"" | tr -d '[:space:]')
  echo "node $id"
  api "-o /dev/null -w 'pre-config %{http_code}\n' -X PUT -d '{\"os\":\"alpine\",\"mounts\":[]}' https://10.0.2.100:8443/api/nodes/$id/pre-config"
  api "-w ' reboot %{http_code}\n' -X POST https://10.0.2.100:8443/api/nodes/$id/reboot"
  wait_for 900 "$mac active and Ready" "vm \"sudo -u postgres psql -d kea -tAc \\\"select status, k8s_ready from worker_nodes where node_id='$id'\\\"\" | grep -qx 'active|t'"
  vm "sudo k3s kubectl get nodes --no-headers"
  NODE=$id
}
join 52:54:00:00:03:01
# Power cycle: the worker must rejoin with no operator action.
echo system_reset | nc -U $ST/worker.mon >/dev/null
wait_for 300 "worker 1 NotReady during power cycle" "vm \"sudo -u postgres psql -d kea -tAc \\\"select status, k8s_ready from worker_nodes where node_id='$NODE'\\\"\" | grep -qx 'active|f'"
wait_for 900 "worker 1 rejoined after power cycle" "vm \"sudo -u postgres psql -d kea -tAc \\\"select status, k8s_ready from worker_nodes where node_id='$NODE'\\\"\" | grep -qx 'active|t'"
N1=$NODE
echo quit | nc -U $ST/worker.mon >/dev/null; rm -f $ST/worker.pid
wait_for 300 "worker 1 k8s_ready false after stop" "vm \"sudo -u postgres psql -d kea -tAc \\\"select k8s_ready from worker_nodes where node_id='$N1'\\\"\" | grep -qx f"
join 52:54:00:00:03:02
vm "sudo -u postgres psql -d kea -tAc 'select node_id, status, k8s_ready from worker_nodes'"
echo quit | nc -U $ST/worker.mon >/dev/null; rm -f $ST/worker.pid

# --- A7 and Task 20 checks on the installed node.
vm 'cd ~/repo && sudo bash installer/install.sh --config ~/install.conf --check --diff 2>&1 | grep -E "RECAP|localhost|^[-+][^-+]|install.sh" | grep -v "^+++\|^---" | head -20'
vm 'cd ~/repo && sudo bash installer/install.sh --cidr 8.8.8.0/24 --external-vip 10.0.2.100 --admin-user a --admin-password xxxxxxxx --ha-posture single --non-interactive --check 2>&1 | tail -1'
vm 'cd ~/repo && sudo bash installer/install.sh --config ~/install.conf --cidr 10.20.0.0/24 --non-interactive 2>&1 | tail -1'
vm 'cd ~/repo && sudo INSTALL_STATE_DIR=/tmp/fresh-state script -qec "bash installer/install.sh --check" /dev/null <<IN 2>&1 | tr -d "\r" | tail -8
10.10.0.0/24
10.0.2.100
admin
'"$TEST_ADMIN_PASSWORD"'
'"$TEST_ADMIN_PASSWORD"'
single

IN'
vm 'ls ~/repo/installer; sudo test -e /var/lib/k8s-appliance/install/done && echo "done list exists" || echo "no done list"'
echo DONE
