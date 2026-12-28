#!/usr/bin/env bash
# Alpine lts flavor: re-run every admin node with ALPINE_FLAVOR=lts, then power cycle the worker of the
# host architecture. It must boot the lts kernel and rejoin Ready. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 2 "$1"; }
W=$(node_of $WMAC); [ -n "$W" ] || { echo "FAIL no worker with MAC $WMAC"; exit 1; }
kver() { vm 2 "sudo k3s kubectl get nodes -l appliance/node-id=$W -o jsonpath='{.items[0].status.nodeInfo.kernelVersion}'"; }

FLAVOR=${FLAVOR:-lts}; export ALPINE_FLAVOR=$FLAVOR; A=${WORKER_ARCH:-$HOST_ARCH}
echo "=== deploy with ALPINE_FLAVOR=$FLAVOR"
for n in $(admins); do copy_repo $n; d=$(rerun $n); echo "admin$n: $d"; [ -n "$d" ] || { echo "FAIL admin$n run"; exit 1; }; done
for n in $(admins); do
  check "admin$n image kernel" "$(vm $n 'ls /srv/ipxe/images/alpine/$(ls /srv/ipxe/images/alpine | sort -n | tail -1)/'$A' | grep ^vmlinuz')" vmlinuz-$FLAVOR
  check "admin$n has the $FLAVOR modloop" "$(vm $n "test -s /srv/ipxe/alpine/$A/modloop-$FLAVOR && echo yes")" yes
  check "admin$n saved the flavor" "$(vm $n 'sudo grep -c "^ALPINE_FLAVOR='$FLAVOR'$" /var/lib/k8s-appliance/install/inputs')" 1
done
check "same modloop on every node" "$(for n in $(admins); do vm $n "sha256sum /srv/ipxe/alpine/$A/modloop-$FLAVOR" | cut -c1-64; done | sort -u | wc -l | tr -d ' ')" 1
echo "kernel before: $(kver)"

echo "=== power cycle the worker"
# k8s-node-sync reserves the address of a worker configured before reservations existed.
IP0=$(node_ip $W)
wait_until 120 "the worker address $IP0 is reserved" "[ \"\$(reserved $WMAC)\" = $IP0 ]"
echo quit | nc -U -w 2 $S/worker.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker.pid
wait_until 180 "worker not Ready" "[ \"\$(sql \"select k8s_ready::text from worker_nodes where node_id = '$W'\")\" = false ]"
$T worker
wait_until 1500 "worker Ready again" "[ \"\$(sql \"select k8s_ready::text from worker_nodes where node_id = '$W'\")\" = true ]"
k=$(kver); echo "kernel after: $k"
check "worker runs the $FLAVOR kernel" "$(echo "$k" | grep -c -- "-$FLAVOR\$")" 1
check "worker status" "$(sql "select status from worker_nodes where node_id = '$W'")" active
check "same address after the power cycle" "$(node_ip $W)" "$IP0"
grep -a -m1 -o "Linux version [^ ]*" $S/worker.log | tail -1

echo "=== idempotent"
rerun_all
echo "ALL PASS"
