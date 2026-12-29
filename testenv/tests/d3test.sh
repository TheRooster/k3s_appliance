#!/usr/bin/env bash
# D3: forced removal of a dead admin node. Starts with admin2 and admin3 joined, admin1 removed.
# Refusal checks, rejoin admin1, then kill the external VIP holder H. A join of admin4 from a clean disk
# is refused while H's member is down (deprovision plan D1b), and admin4 is deleted again. H is
# force-removed from the node G that took the VIP, wiped, and joins again from G with the same CA key.
# 2 of 3 etcd members stay alive, and 3 VMs run at most. Stops at the first failure. STAGE=e resumes at
# the kill of H.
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
HIP=$(su_sql $G "select host(internal_ip) from admin_nodes where node_id = 'admin$H'")

echo "=== admin4 from a clean disk: its join is refused while admin$H is down"
# The backend refuses a join under a name that admin_nodes holds, so the refused joiner is admin4.
wipe 4
check "join with admin$H down refused" "$(join 4 $G)" failed
check "refusal names the down member" "$(su_sql $G "select message like '%member is down: https://$HIP:2379%Nothing was changed%' from admin_join_tokens where join_id = (select max(join_id) from admin_join_tokens)")" t
check "no learner added" "$(members $G | grep -c ', true$')" 0
off_admin 4

echo "=== forced removal of admin$H from admin$G, then admin$H joins from admin$G"
check "force-remove admin$H" "$(force $H $G)" done
# The join service of any admin node can take an operation from the shared queue.
ctl=$(su_sql $G "select controller from node_ops order by op_id desc limit 1")
check "run by a survivor ($ctl)" "$([ -n "$ctl" ] && [ "$ctl" != admin$H ] && echo yes)" yes
gone $H $G
whole $G 2
wipe $H
check "join admin$H from admin$G" "$(join $H $G)" done
check "controller of that join" "$(su_sql $G "select controller from admin_join_tokens order by join_id desc limit 1")" admin$G
check "ca.key on admin$H identical" "$(vm $H 'sudo sha256sum /etc/etcd/pki/ca.key' | awk '{print $1}')" "$(vm $G 'sudo sha256sum /etc/etcd/pki/ca.key' | awk '{print $1}')"
whole $G 3
# One re-run at the end: every node that stayed or joined changes nothing.
rerun_all
echo DONE
