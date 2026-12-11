#!/usr/bin/env bash
# Full run from clean VM disks: install admin1, then the J1 and J1b acceptance scripts, then a real
# join of admin2 (jointest.sh). Destroys the admin1 and admin2 disks. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
T=testenv/testenv.sh; S=testenv/.state
echo "=== teardown"; $T down
rm -f $S/admin.qcow2 $S/admin-vars.fd $S/admin2.qcow2 $S/admin2-vars.fd $S/admin.log $S/admin2.log $S/worker.log
echo "=== up"; $T up | tail -1; ADMIN=2 ADMIN_MEM=3072 $T up | tail -1
echo "=== install admin1"
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | $T ssh 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo' 2>/dev/null
$T ssh 'umask 077; printf "%s\n" CIDR=10.10.0.0/24 EXTERNAL_VIP=192.168.105.250 ADMIN_USER=admin ADMIN_PASSWORD='"$TEST_ADMIN_PASSWORD"' HA_POSTURE=single ALPINE_ARCHES=x86_64 ALPINE_FLAVOR=virt ALPINE_KERNEL_ARGS=console=ttyS0 > ~/inst.conf; cd ~/repo && sudo bash installer/install.sh --config ~/inst.conf --non-interactive 2>&1 | tail -3' 2>/dev/null
# A second install run and a check run must both change nothing.
for opts in "" "--check --diff"; do
  echo "=== re-run admin1 $opts"
  check "re-run $opts" "$($T ssh "cd ~/repo && sudo bash installer/install.sh --non-interactive $opts 2>&1" 2>/dev/null | grep -o 'changed=[0-9]*' | tail -1)" changed=0
done
echo "=== J1"; $D/j1test.sh 2>&1 | grep -E "PASS|FAIL|final state|fatal|admin[12] +:" || { echo "=== J1 FAILED, stopping"; exit 1; }
# J1 ends with a real join, and J1b needs an admin2 without an install: remove it and wipe its disk.
echo "=== remove admin2"
check "removal of admin2" "$(remove admin2 '{"force": false}' 1)" done
wipe 2
wait_until 300 "cloud-init on admin2" "vm 2 'cloud-init status --wait' >/dev/null"
echo "=== J1b"; $D/j1btest.sh 2>&1 | grep -E "PASS|FAIL|install.sh:|DONE|localhost" || { echo "=== J1b FAILED, stopping"; exit 1; }
echo "=== join admin2"; JOIN_ADMIN=2 $D/jointest.sh 2>&1 | grep -E "PASS|FAIL|SKIP" || { echo "=== join FAILED"; exit 1; }
echo "=== FULLTEST END"
