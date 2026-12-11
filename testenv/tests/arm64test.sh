#!/usr/bin/env bash
# aarch64 worker: a new arm64 VM (worker2, own MAC) starts the iPXE project's arm64 EFI binary, is
# discovered, gets a pre-config and a reboot from the API, joins k3s Ready, and is then
# deprovisioned through the shared operation queue. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 2 "$1"; }
MAC=52:54:00:00:04:01
APP=/private/tmp/claude-501/s/092159987767/scratchpad/ipxe-arm64.efi
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
off2() { echo quit | nc -U -w 2 $S/worker2.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker2.pid; }

echo "=== deploy with ALPINE_ARCHES=\"x86_64 aarch64\" (the test install pinned x86_64)"
for n in 1 2 3 4; do
  d=$(vm $n "cd ~/repo && sudo ALPINE_ARCHES='x86_64 aarch64' bash installer/install.sh --non-interactive 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}')
  echo "admin$n: $d"; [ -n "$d" ] || { echo "FAIL admin$n run"; exit 1; }
done
echo "=== arm64 boot files on every admin node"
for n in 1 2 3 4; do
  check "admin$n maps option 93 value 11" "$(vm $n 'python3 -c "import json; print(json.load(open(\"/etc/k8s-appliance/ipxe-boot-files.json\")).get(\"11\"))"')" ipxe-efi-arm64.efi
  check "admin$n has aarch64 Alpine" "$(vm $n 'python3 -c "import json; print(json.load(open(\"/srv/ipxe/alpine/manifest.json\"))[\"arches\"][\"aarch64\"][\"kernel\"])"')" vmlinuz-lts
done
check "same arm64 iPXE on every node" "$(for n in 1 2 3 4; do vm $n 'sha256sum /srv/tftp/ipxe-efi-arm64.efi' | cut -c1-64; done | sort -u | wc -l | tr -d ' ')" 1
vm 2 'cat /srv/tftp/ipxe-efi-arm64.efi' > $APP
check "TFTP serves it" "$(vm 2 "curl -s -o /dev/null -w '%{size_download}' tftp://$(ip_of 2 2)/ipxe-efi-arm64.efi")" "$(wc -c < $APP | tr -d ' ')"

echo "=== discovery"
off2; rm -f $S/worker2-vars.fd
sql "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac = '$MAC');
     delete from worker_nodes where current_mac = '$MAC'" >/dev/null
WORKER=2 WORKER_ARCH=aarch64 WORKER_MAC=$MAC WORKER_EFI_APP=$APP $T worker
wait_until 600 "arm64 node discovered" "[ -n \"\$(row node_id)\" ]"
ID=$(row node_id)
check "reported arch" "$(row "hw_facts ->> 'arch'")" aarch64
wait_until 120 "IP reported" "[ -n \"\$(row \"hw_facts ->> 'ip'\")\" ]"

echo "=== pre-config, reboot, join"
check "login" "$(login)" 200
check "pre-config" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"os": "alpine", "mounts": []}' $U/api/nodes/$ID/pre-config)" 200
check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
wait_until 1200 "arm64 worker Ready" "[ \"\$(row 'k8s_ready::text')\" = true ]"
check "status" "$(row status)" active
k8s=node-${ID:0:8}
check "k3s arch label" "$(vm 2 "sudo k3s kubectl get node $k8s -o jsonpath='{.metadata.labels.kubernetes\.io/arch}'")" arm64
echo "kernel: $(vm 2 "sudo k3s kubectl get node $k8s -o jsonpath='{.status.nodeInfo.kernelVersion}'")"

echo "=== deprovision through the shared queue"
op=$(api -X POST $U/api/nodes/$ID/deprovision | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])')
wait_until 900 "removal finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
sql "select controller, message from node_ops where op_id = $op"
check "removal done" "$(sql "select state from node_ops where op_id = $op")" done
check "row gone" "$(row count\(\*\))" 0
check "k3s node gone" "$(vm 2 "sudo k3s kubectl get node $k8s --no-headers --ignore-not-found" | wc -l | tr -d ' ')" 0
off2
echo "ALL PASS"
