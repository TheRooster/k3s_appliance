#!/usr/bin/env bash
# The VM test suite (specs/test-suite-plan.md), in stages that share one cluster shape each:
#   testenv/suite.sh [--from N] [--only N] [--resume TEST] [--list]
# --resume TEST starts stage N (from --from) at TEST on the cluster as it is: the stage setup and the tests before
# TEST are skipped. Use it after a fix, when TEST failed and the cluster is still in place. TEST is a name, or a
# name and its settings as the PASS line shows them (imagejointest IMG=... ROOT=...).
# Each stage deploys once, then runs its tests with SKIP_DEPLOY=1. Logs go to testenv/.state/suite/NN-name.log.
# A test that exits 77 is a skip (a foreign architecture without EMULATE=1). The first failure stops the suite.
# Stage 3 destroys the admin VM disks and installs admin1 from scratch, stage 9 does the same with Rocky 9.
# 3 admin VMs run at most. A VM's disks are deleted when no later test needs them, and all of them at the end.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
: "${TEST_ADMIN_PASSWORD:=$(cat "$HERE/.state/admin-password" 2>/dev/null)}"
. "$HERE/tests/lib.sh"
LOGS=$S/suite
FROM=1 ONLY="" RESUME="" SKIPS=()

STAGES=(
  "1 unit"
  "2 images"
  "3 install"
  "4 two-admins"
  "5 worker"
  "6 firmware"
  "7 three-admins"
  "8 admin-removal"
  "9 distro"
)
while [ $# -gt 0 ]; do
  case "$1" in
    --from) FROM=$2; shift 2 ;;
    --only) ONLY=$2; shift 2 ;;
    --resume) RESUME=$2; shift 2 ;;
    --list) printf '%s\n' "${STAGES[@]}"; exit 0 ;;
    *) echo "usage: $0 [--from N] [--only N] [--resume TEST] [--list]" >&2; exit 2 ;;
  esac
done
mkdir -p "$LOGS"

# stamp: put the time in front of every line.
stamp() { local l; while IFS= read -r l; do printf '%s %s\n' "$(date +%H:%M:%S)" "$l"; done; }
# t NAME [VAR=VALUE...]: run testenv/tests/NAME.sh with the stage's deploy already done. Each log line starts with
# its time.
t() {
  local name=$1 log rc t0=$SECONDS; shift
  if [ -n "$RESUME" ]; then [ "$name" = "$RESUME" ] || [ "$name $*" = "$RESUME" ] || return 0; RESUME=""; fi
  log="$LOGS/$(printf '%02d' "$STAGE")-$name${1:+-${1//[^A-Za-z0-9]/_}}.log"
  env SKIP_DEPLOY=1 "$@" bash "$D/$name.sh" 2>&1 | stamp > "$log"; rc=$?
  case $rc in
    0) echo "PASS $name $* ($((SECONDS - t0)) s)" ;;
    77) echo "SKIP $name $*: $(grep -m1 -E '^[0-9:]+ SKIP' "$log" | cut -d' ' -f2-)"; SKIPS+=("$name $*") ;;
    *) echo "FAIL $name $* (exit $rc), log $log"; grep -m3 -E '^[0-9:]+ FAIL' "$log"; exit 1 ;;
  esac
}
# tw NAME [VAR=VALUE...]: t with an active worker first, also when --resume starts at NAME.
tw() {
  if [ -n "$RESUME" ] && [ "$1" != "$RESUME" ] && [ "$*" != "$RESUME" ]; then return 0; fi
  first_worker; t "$@"
}
# clear_vms: power off every VM and delete every admin and worker disk.
clear_vms() {
  local n
  $T down >/dev/null 2>&1
  for n in 1 2 3 4; do rm -f "$S/$(name "$n").qcow2" "$S/$(name "$n")-vars.fd" "$S/$(name "$n").log"; done
  rm -rf "$S"/worker*-vars.fd "$S"/worker*-data*.qcow2 "$S"/worker*-efi "$S"/worker*.log
}
# fresh_admins N...: clear_vms, then start admin N... again. Every disk belongs to the cluster that ends here, so a
# later join of admin3 or admin4 starts clean too.
fresh_admins() {
  local n
  clear_vms
  for n in "$@"; do ADMIN=$n ADMIN_MEM=$([ "$n" = 1 ] && echo 4096 || echo 3072) $T up | tail -1; done
}
# install1: the first install of admin1 from a config file, then a re-run and a check run that change nothing.
install1() {
  copy_repo 1
  vm 1 "umask 077; printf '%s\n' CIDR=10.10.0.0/24 EXTERNAL_VIP=192.168.105.250 ADMIN_USER=admin \
    ADMIN_PASSWORD='$TEST_ADMIN_PASSWORD' HA_POSTURE=single > ~/inst.conf
    cd ~/repo && sudo $(install_env) bash installer/install.sh --config ~/inst.conf --non-interactive 2>&1 | tail -3"
  check "re-run" "$(rerun 1)" changed=0
  check "check run" "$(vm 1 "cd ~/repo && sudo bash installer/install.sh --non-interactive --check --diff 2>&1" | grep -o 'changed=[0-9]*' | tail -1)" changed=0
}
# s CMD...: a stage setup step, skipped while --resume has not reached its test.
s() { [ -n "$RESUME" ] || "$@"; }
# stop_workers: power off every worker and delete its disks. Workers boot from the network, so a later join
# starts them again with new blank disks.
stop_workers() {
  local w
  for w in "" 2 3 4 5; do
    [ -f "$S/worker$w.pid" ] && off_worker "$w"
    rm -rf "$S/worker$w-vars.fd" "$S/worker$w-x86-vars.fd" "$S"/worker$w-data*.qcow2 "$S/worker$w-efi"
  done
  return 0
}

# make lint fails on findings in the committed tree (shell, Python and Ansible), so stage 1 runs the unit tests only.
stage_unit() { make -C "$PWD" test; }
stage_images() { $T down >/dev/null 2>&1; "$HERE/build-images.sh"; }
stage_install() {
  s fresh_admins 1 2
  s install1
  t tuitest; t d0test; t uploadtest; t userstest; t acmetest
  # backuptest restores etcd, which needs a cluster with one admin node.
  t backuptest
  t j1test
  # J1 ends with a real join of admin2. J1b needs an admin2 without an install.
  s unjoin 2
  t j1btest
  t jointest JOIN_ADMIN=2
}
# clean N: start admin N again from a clean disk, for a test that joins it.
clean() {
  wipe "$1"
  wait_until 300 "cloud-init on admin$1" "vm $1 'cloud-init status --wait'"
}
# unjoin N: remove admin N live, then clean it.
unjoin() {
  check "removal of admin$1" "$(remove "admin$1" '{"force": false}' 1)" "done"
  clean "$1"
}
stage_two_admins() {
  s stop_workers; s deploy
  t lbpooltest SKIP_DEPLOY=
  t queuetest; t fwtest; t vrrptest; t switchtest
}
# first_worker: an active and Ready worker with the MAC WMAC. Some tests end with the worker removed, so the stage
# calls it again before the tests that need one.
first_worker() {
  check "login" "$(login)" 200
  local id; id=$(node_of $WMAC)
  [ -n "$id" ] && [ -f $S/worker.pid ] && [ "$(su_sql 1 "select status || '|' || k8s_ready from worker_nodes where node_id = '$id'")" = 'active|true' ] && return
  [ -z "$id" ] || [ "$(su_sql 1 "select status from worker_nodes where node_id = '$id'")" != active ] || deprovision "$id" >/dev/null
  wipe_worker "" $WMAC
  join_worker "" $WMAC >/dev/null
}
stage_worker() {
  s deploy; s first_worker
  t ipxetest; t authtest; t discotest; t leasetest; t statustest
  t poolstest; t hosttest
  tw appstest; t appliertest; tw lbtest; tw sshkeystest; t sshtest; t disktest
  local dir
  t imagejointest IMG=builtin
  for dir in "$S"/images/*-"$HOST_ARCH"; do
    [ -f "$dir/kernel-args" ] || continue
    t imagejointest IMG="$dir" ROOT="$(root_file "$dir")"
  done
  t d1test
}
stage_firmware() {
  s deploy
  t efitest; t ltstest
  # ltstest leaves the lts flavor. The deploy puts virt back for the stages after this one.
  deploy
}
stage_three_admins() {
  s stop_workers; s deploy
  t imagesynctest JOIN_ADMIN=3
  t switchtest TARGET=admin3
  t imagetest
  # mvpcheck needs the active worker. 3 admin nodes and a worker fit in 16 GB, 4 admin nodes and a worker do not.
  tw mvpcheck
}
# Every test here keeps 3 admin VMs at most: a forced removal leaves 2 of 3 etcd members alive.
stage_admin_removal() {
  # d2test removes admin3 while it leads Patroni. j3fail joins admin3 from a clean disk to admin1 and
  # admin2. d2test then removes admin1 while it holds the external VIP.
  s stop_workers; s deploy
  t d2test PART=leader
  s clean 3
  t j3fail
  t d2test PART=admin1
  t d3test; t d4test
}
env_rocky() { ADMIN_IMAGE=rocky fresh_admins 1 2; install1; }
stage_distro() {
  s env_rocky
  t distrotest A=1 B=2 IMAGE=rocky OTHER="debian 12"
}

if [ "$HOST_OS" = darwin ] && pgrep -qx com.docker.backend; then
  echo "warning: Docker Desktop is running and holds up to its memory cap. The VM stages need that memory."
fi
echo "host: $HOST_OS $HOST_ARCH ($HOST_FAMILY), EMULATE=${EMULATE:-0}"
for s in "${STAGES[@]}"; do
  STAGE=${s%% *} n=${s#* }
  [ "$STAGE" -ge "$FROM" ] || continue
  [ -z "$ONLY" ] || [ "$STAGE" = "$ONLY" ] || continue
  echo "=== stage $STAGE: $n ($(date +%H:%M:%S))"
  t0=$SECONDS
  "stage_${n//-/_}" || { echo "=== stage $STAGE failed"; exit 1; }
  echo "=== stage $STAGE done in $(( (SECONDS - t0) / 60 )) min"
done
clear_vms
echo "=== suite done"
[ ${#SKIPS[@]} -eq 0 ] || { echo "skipped:"; printf '  %s\n' "${SKIPS[@]}"; }
