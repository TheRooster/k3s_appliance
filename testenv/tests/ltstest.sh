#!/usr/bin/env bash
# Alpine lts flavor: re-run every admin node with ALPINE_FLAVOR=lts, then power cycle the x86_64
# worker. It must boot the lts kernel and rejoin Ready. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 2 "$1"; }
W=b314cd51-680f-4ee4-a1bf-eaa86e33ae89
kver() { vm 2 "sudo k3s kubectl get node node-${W:0:8} -o jsonpath='{.status.nodeInfo.kernelVersion}'"; }
rerun_flavor() { vm "$1" "cd ~/repo && sudo ALPINE_FLAVOR=$2 bash installer/install.sh --non-interactive 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}'; }

FLAVOR=${FLAVOR:-lts}
echo "=== deploy with ALPINE_FLAVOR=$FLAVOR"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun_flavor $n $FLAVOR); echo "admin$n: $d"; [ -n "$d" ] || { echo "FAIL admin$n run"; exit 1; }; done
for n in 1 2 3 4; do
  check "admin$n manifest kernel" "$(vm $n 'python3 -c "import json; print(json.load(open(\"/srv/ipxe/alpine/manifest.json\"))[\"arches\"][\"x86_64\"][\"kernel\"])"')" vmlinuz-$FLAVOR
  check "admin$n has the $FLAVOR modloop" "$(vm $n "test -s /srv/ipxe/alpine/x86_64/modloop-$FLAVOR && echo yes")" yes
  check "admin$n saved the flavor" "$(vm $n 'sudo grep -c "^ALPINE_FLAVOR='$FLAVOR'$" /var/lib/k8s-appliance/install/inputs')" 1
done
check "same modloop on every node" "$(for n in 1 2 3 4; do vm $n "sha256sum /srv/ipxe/alpine/x86_64/modloop-$FLAVOR" | cut -c1-64; done | sort -u | wc -l | tr -d ' ')" 1
echo "kernel before: $(kver)"

echo "=== power cycle the worker"
echo quit | nc -U -w 2 $S/worker.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker.pid
wait_until 180 "worker not Ready" "[ \"\$(sql \"select k8s_ready::text from worker_nodes where node_id = '$W'\")\" = false ]"
$T worker
wait_until 1500 "worker Ready again" "[ \"\$(sql \"select k8s_ready::text from worker_nodes where node_id = '$W'\")\" = true ]"
k=$(kver); echo "kernel after: $k"
check "worker runs the $FLAVOR kernel" "$(echo "$k" | grep -c -- "-$FLAVOR\$")" 1
check "worker status" "$(sql "select status from worker_nodes where node_id = '$W'")" active
grep -a -m1 -o "Linux version [^ ]*" $S/worker.log | tail -1

echo "=== idempotent"
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo "ALL PASS"
