#!/usr/bin/env bash
# One-distribution cluster: admin A (installed) serves a BIOS x86_64 worker, refuses a join request
# that claims another distribution, joins admin B of the same distribution, then reboots B: its
# internal address must come back from the network config the play wrote. Stops at the first
# failure. EL9 sudo leaves /usr/local/bin out of PATH, so commands run with a fixed PATH.
# Rocky: A=3 B=4 OTHER="debian 12". Ubuntu: A=1 B=2 IMAGE=ubuntu OTHER="rocky 9".
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
A=${A:-3}; B=${B:-4}; IMAGE=${IMAGE:-rocky}; OTHER=${OTHER:-debian 12}
P='sudo env PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
E="$P ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key"
K="$P k3s kubectl"
sql() { su_sql $A "$1"; }
MAC=${WORKER_MAC:-52:54:00:00:03:01}
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
avcs() { vm "$1" "sudo grep -c 'avc:  denied' /var/log/audit/audit.log"; }

if [ -z "${SKIP_WORKER:-}" ]; then
echo "=== worker on the cluster"
check "login" "$(login)" 200
# A resumed run finds the worker of the run before it active. The reboot API queues a drain for an active worker.
if [ "$(row "status || '|' || k8s_ready")" = 'active|true' ]; then
  ID=$(row node_id); echo "worker $ID is active from an earlier run"
else
  echo quit | nc -U -w 2 $S/worker.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker.pid
  WORKER_MAC=$MAC $T worker
  wait_until 900 "worker discovered" "[ -n \"\$(row node_id)\" ]"
  ID=$(row node_id)
  check "pre-config" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"mounts": []}' $U/api/nodes/$ID/pre-config)" 200
  check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
  wait_until 1500 "worker Ready" "[ \"\$(row 'k8s_ready::text')\" = true ]"
fi
check "worker status" "$(row status)" active
check "k3s sees the worker" "$(vm $A "$K get nodes -l appliance/node-id=$ID --no-headers" | awk '{print $2}')" Ready
fi

echo "=== a join request from another distribution is refused"
vm $B true || { ADMIN=$B ADMIN_IMAGE=$IMAGE ADMIN_MEM=3072 $T up | tail -1; }
copy_repo $B
check "login" "$(login)" 200
cmd=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
tok=$(echo "$cmd" | cut -d"'" -f2)
addr=$(echo "$cmd" | sed -E 's/.*--address ([^/ ]+).*/\1/')
[ -n "$tok" ] && [ -n "$addr" ] || { echo "FAIL could not read token or address from: $cmd"; exit 1; }
# join.sh puts the reserved address on the internal NIC. Ubuntu leaves that NIC down until then.
# The external NIC is the one toward the host. The internal NIC can hold a second default route from a Kea lease.
nic=$(vm $B "ip -o link | awk -F': ' '\$2 != \"lo\" { print \$2 }' | grep -vx \"\$(ip -o route get 192.168.105.1 | sed -E 's/.* dev ([^ ]+).*/\1/')\" | head -1")
[ -n "$nic" ] || { echo "FAIL no internal NIC on admin$B"; exit 1; }
vm $B "sudo ip link set $nic up; ip -4 -o addr show $nic | grep -q ' $addr/' || sudo ip addr add $addr/24 dev $nic"
body=$(python3 -c 'import json,sys; print(json.dumps({"token": sys.argv[1], "hostname": "admin%s" % sys.argv[4], "address": sys.argv[2], "internal_iface": sys.argv[6], "ssh_host_key": sys.argv[3], "os": sys.argv[5], "check": True}))' "$tok" "$addr" "$(vm $B 'cat /etc/ssh/ssh_host_ed25519_key.pub')" $B "$OTHER" "$nic")
r=$(printf '%s' "$body" | vm $B "curl -s -w ' %{http_code}' -H 'Content-Type: application/json' --data-binary @- http://$(ip_of $A $A)/admin-join/request")
echo "$r"
check "refused with 409" "${r##* }" 409
# The pattern is built first: an ssh inside the grep arguments would read the piped answer.
mine="$(vm $A 'sed -n "s/^ID=//p" /etc/os-release | tr -d \"') $(vm $A 'sed -n "s/^VERSION_ID=//p" /etc/os-release | tr -d \" | cut -d. -f1')"
check "message names both" "$(echo "$r" | grep -c "runs $mine.*runs $OTHER")" 1

echo "=== join admin$B ($IMAGE)"
st=$(join $B $A); check "join admin$B" "$st" done
ep="https://$(ip_of $A $A):2379"
check "etcd members" "$(vm $A "$E --endpoints $ep member list" | grep -c started)" 2
check "Patroni members" "$(vm $A "$P patronictl -c /etc/patroni/config.yml list -f json" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" 2
wait_until 300 "admin$B Ready in k3s" "[ \"\$(vm $A \"$K get node admin$B --no-headers\" | awk '{print \$2}')\" = Ready ]"
if [ "$IMAGE" = rocky ]; then
  for n in $A $B; do check "admin$n SELinux" "$(vm $n getenforce)" Enforcing; echo "admin$n AVC denials: $(avcs $n)"; done
fi

echo "=== reboot admin$B: the internal address comes back"
bip=$(ip_of $B $A)
vm $B 'sudo systemctl reboot' || true
sleep 20
wait_until 600 "admin$B back on SSH" "vm $B true"
check "admin$B internal address" "$(vm $B "ip -4 -o addr" | grep -c " $bip/")" 1
wait_until 600 "etcd healthy on both" "vm $A \"$E --endpoints $ep endpoint health --cluster 2>&1\" | grep -c 'is healthy' | grep -qx 2"
wait_until 600 "admin$B Ready again" "[ \"\$(vm $A \"$K get node admin$B --no-headers\" | awk '{print \$2}')\" = Ready ]"

echo "=== idempotent"
for n in $A $B; do copy_repo $n; check "admin$n re-run" "$(rerun $n)" changed=0; done
echo "ALL PASS"
