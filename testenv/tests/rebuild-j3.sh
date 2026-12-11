#!/usr/bin/env bash
# Clean rebuild: admin1 installed, admin2 and admin3 joined, then the J3 failure test joins admin4.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; D=testenv/.state/scripts
step() { echo "=== $*"; }
step bootstrap; $D/bootstrap.sh || exit 1
step "join admin2"; JOIN_ADMIN=2 $D/jointest.sh || exit 1
step "join admin3"; ADMIN=3 ADMIN_MEM=3072 $T up | tail -1; $D/update.sh || exit 1; JOIN_ADMIN=3 $D/jointest.sh || exit 1
step "J3 failure on admin4"; ADMIN=4 ADMIN_MEM=3072 $T up | tail -1; $D/update.sh || exit 1; $D/j3fail.sh
