#!/usr/bin/env bash
# SSH and disk tools on pre-config workers, the whole feature (specs/preconfig-ssh-plan.md step S6). It runs the step
# tests in order: the key API and the admin page (S1 and S5), sshd and the tools on a waiting worker (S2), and the disk
# model, the format guard and the mounts of partitions, volumes and arrays over 2 boots (S3 and S4).
# Needs the Debian test cluster. The first step deploys the repository, the others reuse it. Stops at the first failure.
set -u -o pipefail
cd "$(dirname "$0")/../.." || exit 1
here=testenv/tests
step() { echo "=== $1"; shift; "$@" || { echo "FAIL $1"; exit 1; }; }
step "key API and admin page" env SKIP_DEPLOY=${SKIP_DEPLOY:-} bash $here/sshkeystest.sh
step "sshd and tools" env SKIP_DEPLOY=1 bash $here/sshtest.sh
step "disks, volumes and arrays" env SKIP_DEPLOY=1 bash $here/disktest.sh
echo "=== PRECONFIGTEST END"
