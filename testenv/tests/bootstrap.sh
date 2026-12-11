#!/usr/bin/env bash
# Clean admin VM disks, start admin1 and admin2, install admin1, re-run it. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
T=testenv/testenv.sh; S=testenv/.state
$T down
rm -f $S/admin.qcow2 $S/admin-vars.fd $S/admin2.qcow2 $S/admin2-vars.fd $S/admin3.qcow2 $S/admin3-vars.fd $S/admin4.qcow2 $S/admin4-vars.fd $S/admin4.log $S/admin.log $S/admin2.log $S/admin3.log $S/worker.log $S/worker2.log
$T up | tail -1 || exit 1
ADMIN=2 ADMIN_MEM=3072 $T up | tail -1 || exit 1
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | $T ssh 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo' 2>/dev/null
COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | ADMIN=2 $T ssh 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo' 2>/dev/null
out=$($T ssh 'umask 077; printf "%s\n" CIDR=10.10.0.0/24 EXTERNAL_VIP=192.168.105.250 ADMIN_USER=admin ADMIN_PASSWORD='"$TEST_ADMIN_PASSWORD"' HA_POSTURE=single ALPINE_ARCHES=x86_64 ALPINE_FLAVOR=virt ALPINE_KERNEL_ARGS=console=ttyS0 > ~/inst.conf; cd ~/repo && sudo bash installer/install.sh --config ~/inst.conf --non-interactive 2>&1 | tail -4' 2>/dev/null)
echo "$out"
echo "$out" | grep -q "install finished" || { echo "INSTALL FAILED"; exit 1; }
echo "=== re-run"
$T ssh 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep localhost' 2>/dev/null
