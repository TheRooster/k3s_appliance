#!/usr/bin/env bash
# J1b acceptance: admin1 installed, admin2 without an install. The wrapper runs on admin2 in check mode
# and is refused where it must be. The real join is jointest.sh, which fulltest.sh runs next.
set -u
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; U=https://192.168.105.250:8443; C=/tmp/j1bcookie
a1() { $T ssh "$@" 2>/dev/null; }
a2() { ADMIN=2 $T ssh "$@" 2>/dev/null; }
psql1() { a1 "sudo -u postgres psql -d kea -tAc \"$1\""; }
api() { curl -sk -b $C -c $C -H 'Content-Type: application/json' "$@"; }
# The first failed check ends the script with exit 1, so no later step waits on a broken state.
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
copy() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . | "$@" 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo' 2>/dev/null; }

echo "--- setup"
copy $T ssh; copy env ADMIN=2 $T ssh
a1 'cd ~/repo && sudo bash installer/install.sh --non-interactive 2>&1 | grep localhost'
psql1 "update admin_join_tokens set expires_at = now() - interval '1 minute', state = case when state in ('issued','requested','confirmed','running') then 'failed' else state end" >/dev/null
a2 'sudo ip addr flush dev enp0s2; sudo truncate -s 0 /root/.ssh/authorized_keys; sudo rm -rf /var/lib/k8s-appliance'
api -o /dev/null -d '{"username":"admin","password":"testpass123"}' $U/api/login
CMD=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
ID=$(psql1 "select max(join_id) from admin_join_tokens")
echo "${CMD:0:100} ..."

echo "--- check mode"
a2 "cd ~/repo && $CMD --check 2>&1" | tail -3
check "check left no address" "$(a2 'ip -o -4 addr show dev enp0s2 | wc -l' | tr -d ' ')" 0
check "check left authorized_keys empty" "$(a2 'sudo wc -c /root/.ssh/authorized_keys' | awk '{print $1}')" 0
check "check left the token unused" "$(psql1 "select state from admin_join_tokens where join_id=$ID")" issued

echo "--- refusals"
a1 "cd ~/repo && $CMD --check 2>&1" | tail -1
check "join on an installed node refused" "$(a1 "cd ~/repo && $CMD --check >/dev/null 2>&1; echo \$?")" 1
check "bad address refused" "$(a2 "cd ~/repo && ${CMD/--address 10.10.0.3/--address 10.10.0.40} --check >/dev/null 2>&1; echo \$?")" 1

echo DONE
