#!/usr/bin/env bash
# Copy the repo to every running admin VM and re-run install.sh on admin1 (deploys the new code).
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh
for n in 1 2 3 4; do
  ADMIN=$n $T status >/dev/null 2>&1
  [ -f "testenv/.state/$([ $n = 1 ] && echo admin || echo admin$n).pid" ] || continue
  COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | ADMIN=$n $T ssh 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo' 2>/dev/null
done
out=$($T ssh 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep -E "localhost|fatal"' 2>/dev/null); echo "$out"
echo "$out" | grep -q "failed=0" || { echo "UPDATE FAILED"; exit 1; }
