#!/usr/bin/env bash
# UEFI x86_64 worker: power off the worker, start it again with edk2 UEFI firmware. The firmware
# PXE boots ipxe-efi-x86_64.efi over TFTP (DHCP option 93 value 7), then the usual real boot follows.
# The worker must rejoin Ready. At the end it goes back to BIOS. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 2 "$1"; }
W=b314cd51-680f-4ee4-a1bf-eaa86e33ae89
ready() { sql "select k8s_ready::text from worker_nodes where node_id = '$W'"; }
off() { echo quit | nc -U -w 2 $S/worker.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker.pid; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
for n in 1 2 3 4; do
  check "admin$n maps option 93 value 7" "$(vm $n 'python3 -c "import json; print(json.load(open(\"/etc/k8s-appliance/ipxe-boot-files.json\"))[\"7\"])"')" ipxe-efi-x86_64.efi
done

echo "=== UEFI boot"
off
wait_until 180 "worker not Ready" "[ \"\$(ready)\" = false ]"
t=$(date -u '+%Y-%m-%d %H:%M:%S')
WORKER_FW=efi $T worker
wait_until 1500 "worker Ready after a UEFI boot" "[ \"\$(ready)\" = true ]"
check "firmware was UEFI" "$(grep -a -c 'UEFI\|EFI v2\|BdsDxe' $S/worker.log | grep -c '^[1-9]')" 1
check "iPXE EFI build ran" "$(grep -a -c 'iPXE' $S/worker.log | grep -c '^[1-9]')" 1
tftp=$(for n in 1 2 3 4; do vm $n "sudo journalctl -u tftpd-hpa --since '$t' --no-pager" ; done | grep -c 'ipxe-efi-x86_64.efi')
echo "TFTP log lines for the EFI binary: $tftp"
check "worker status" "$(sql "select status from worker_nodes where node_id = '$W'")" active

echo "=== back to BIOS"
off
wait_until 180 "worker not Ready" "[ \"\$(ready)\" = false ]"
$T worker
wait_until 1500 "worker Ready after a BIOS boot" "[ \"\$(ready)\" = true ]"
echo "ALL PASS"
