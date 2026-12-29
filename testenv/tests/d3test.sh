#!/usr/bin/env bash
# D3: forced removal of a dead admin node. Starts with admin2 and admin3 joined, admin1 removed.
# Refusal checks, rejoin admin1, kill admin3 and force-remove it, wipe and rejoin it, then kill the
# external VIP holder and force-remove it from the node that took the VIP, wipe and rejoin it from
# there. 2 of 3 etcd members stay alive at each forced removal. Stops at the first failure.
# STAGE=c, d or e resumes.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
if [ -z "${STAGE:-}" ]; then
echo "=== deploy to admin2 and admin3, refusals"
# admin1 runs, removed, so the deploy names the joined nodes. suite.sh deploys before the stage.
[ -n "${SKIP_DEPLOY:-}" ] || for n in 2 3; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "login" "$(login)" 200
check "force without the confirmation text" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{"force": true, "confirm": "yes"}' $U/api/admin-nodes/admin3/remove)" 400
check "force on a node that answers SSH" "$(force 3 2)" failed
check "refusal says it is not dead" "$(su_sql 2 "select message like '%answers on%not dead%' from node_ops order by op_id desc limit 1")" t
whole 2 2

echo "=== rejoin admin1"
copy_repo 1; check "join admin1" "$(join 1 2)" done
whole 2 3
fi

if [ -z "${STAGE:-}" ] || [ "$STAGE" = c ]; then
echo "=== admin3 dies, forced removal"
kill_vm 3
wait_until 120 "internal VIP answers" "vm 2 'ping -c1 -W1 10.10.0.1'"
check "force-remove admin3" "$(force 3 2)" done
gone 3 2
whole 2 2
fi

if [ -z "${STAGE:-}" ] || [ "$STAGE" = c ] || [ "$STAGE" = d ]; then
echo "=== admin3 wiped, joins again"
wipe 3
check "join admin3" "$(join 3 2)" done
whole 2 3
fi

echo "=== the external VIP holder dies, forced removal from the node that took the VIP"
H=""; for n in $(admins); do [ "$(vm $n 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" = 1 ] && H=$n; done
[ -n "$H" ] || { echo "FAIL no external VIP holder"; exit 1; }
echo "external VIP on admin$H"
kill_vm $H
G=""; end=$((SECONDS + 120))
until [ -n "$G" ]; do
  for n in $(admins); do [ $n = $H ] && continue; [ "$(vm $n 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')" = 1 ] && G=$n; done
  [ $SECONDS -lt $end ] || { echo "FAIL external VIP did not move"; exit 1; }; sleep 5
done
echo "PASS external VIP moved to admin$G"
wait_until 120 "internal VIP answers" "vm $G 'ping -c1 -W1 10.10.0.1'"
check "force-remove admin$H" "$(force $H $G)" done
# The join service of any admin node can take an operation from the shared queue.
ctl=$(su_sql $G "select controller from node_ops order by op_id desc limit 1")
check "run by a survivor ($ctl)" "$([ -n "$ctl" ] && [ "$ctl" != admin$H ] && echo yes)" yes
gone $H $G
whole $G 2
wipe $H
check "join admin$H from admin$G" "$(join $H $G)" done
check "controller of that join" "$(su_sql $G "select controller from admin_join_tokens order by join_id desc limit 1")" admin$G
whole $G 3
# One re-run at the end: every node that stayed or joined changes nothing.
rerun_all
echo DONE
