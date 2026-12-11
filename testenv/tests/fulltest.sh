#!/usr/bin/env bash
# Full run from clean VM disks: install admin1, then the J1 and J1b acceptance scripts, then a real
# join of admin2 (jointest.sh). Destroys the admin1 and admin2 disks. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; S=testenv/.state
echo "=== teardown"; $T down
rm -f $S/admin.qcow2 $S/admin-vars.fd $S/admin2.qcow2 $S/admin2-vars.fd $S/admin.log $S/admin2.log $S/worker.log
echo "=== up"; $T up | tail -1; ADMIN=2 ADMIN_MEM=3072 $T up | tail -1
echo "=== install admin1"
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | $T ssh 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo' 2>/dev/null
$T ssh 'umask 077; printf "%s\n" CIDR=10.10.0.0/24 EXTERNAL_VIP=192.168.105.250 ADMIN_USER=admin ADMIN_PASSWORD=testpass123 HA_POSTURE=single ALPINE_ARCHES=x86_64 ALPINE_FLAVOR=virt ALPINE_KERNEL_ARGS=console=ttyS0 > ~/inst.conf; cd ~/repo && sudo bash installer/install.sh --config ~/inst.conf --non-interactive 2>&1 | tail -3' 2>/dev/null
echo "=== re-run admin1"
$T ssh 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep localhost' 2>/dev/null
echo "=== J1"; $S/scripts/j1test.sh 2>&1 | grep -E "PASS|FAIL|final state|fatal|admin[12] +:" || { echo "=== J1 FAILED, stopping"; exit 1; }
echo "=== J1b"; $S/scripts/j1btest.sh 2>&1 | grep -E "PASS|FAIL|install.sh:|DONE|localhost" || { echo "=== J1b FAILED, stopping"; exit 1; }
echo "=== join admin2"; JOIN_ADMIN=2 $S/scripts/jointest.sh 2>&1 | grep -E "PASS|FAIL|SKIP" || { echo "=== join FAILED"; exit 1; }
echo "=== FULLTEST END"
