#!/usr/bin/env bash
# D4: cleanup of a failed join. Starts with admin1 to admin4 joined. Removes admin4, then joins it
# with a broken nginx config, so the join fails after etcd promotion and Patroni. Cleans that up
# live, repeats with the node powered off (forced cleanup), then joins a wiped admin4 cleanly.
# Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
# The helpers of the D3 test: vm, check, wait_until, su_sql, api, login, rerun, copy_repo, kill_vm,
# wipe, join, remove, members, gone, whole.
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
C=/tmp/d4cookie
# cleanup JOIN_ID BODY VIA: request the cleanup, wait, print the final state.
cleanup() {
  check "login" "$(login)" 200 >&2
  local r op st end=$((SECONDS + 2700))
  r=$(api -X POST -d "$2" $U/api/admin-nodes/join/$1/cleanup)
  op=$(echo "$r" | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])') || { echo "FAIL request: $r" >&2; exit 1; }
  until st=$(su_sql $3 "select state from node_ops where op_id = $op"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: op $op" >&2; exit 1; }; sleep 15
  done
  su_sql $3 "select message from node_ops where op_id = $op" | head -6 >&2
  echo "$st"
}
last_join() { su_sql 1 "select max(join_id) from admin_join_tokens"; }
# half_joined: admin4 is an etcd voting member and a Patroni member, with no admin_nodes row.
half_joined() {
  check "admin4 in etcd" "$(members 1 | grep -c ', admin4,.*false$')" 1
  check "admin4 in Patroni" "$(vm 1 'sudo patronictl -c /etc/patroni/config.yml list -f json' | grep -c '"admin4"')" 1
  check "admin4 has no admin_nodes row" "$(su_sql 1 "select count(*) from admin_nodes where node_id = 'admin4'")" 0
}
break_nginx() { vm 4 'echo "this is not nginx config;" | sudo tee /etc/nginx/conf.d/zz-d4-broken.conf >/dev/null'; }

echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "migration 0007" "$(su_sql 1 'select version_num from alembic_version')" 0007

echo "=== remove admin4, failed join, live cleanup"
check "remove admin4" "$(remove admin4 '{"force": false}' 1)" done
break_nginx
check "join admin4 with a broken nginx config" "$(join 4 1)" failed
half_joined
J=$(last_join)
check "cleanup of a done join refused" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{}' $U/api/admin-nodes/join/$(su_sql 1 "select max(join_id) from admin_join_tokens where state = 'done'")/cleanup)" 409
check "forced cleanup without the confirmation text" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{"force": true, "confirm": "yes"}' $U/api/admin-nodes/join/$J/cleanup)" 400
check "live cleanup" "$(cleanup $J '{}' 1)" done
gone 4 1
check "admin4 services stopped" "$(vm 4 'systemctl is-active etcd patroni keepalived' | grep -c '^active')" 0
check "admin4 has no secrets" "$(vm 4 'sudo test -e /etc/k8s-appliance/secrets && echo yes || echo no')" no
wait_until 60 "admin4 released its internal address" "[ \"\$(vm 4 'ip -o -4 addr show' | grep -c ' 10\.10\.0\.')\" = 0 ]"
whole 1 3
for n in 1 2 3; do check "admin$n re-run" "$(rerun $n)" changed=0; done

echo "=== failed join, node powered off, forced cleanup"
break_nginx
check "join admin4 with a broken nginx config" "$(join 4 1)" failed
half_joined
J=$(last_join)
check "live cleanup of a dead node refused" "$(kill_vm 4; cleanup $J '{}' 1)" failed
check "forced cleanup" "$(cleanup $J '{"force": true, "confirm": "admin4 is powered off"}' 1)" done
gone 4 1
whole 1 3
for n in 1 2 3; do check "admin$n re-run" "$(rerun $n)" changed=0; done

echo "=== admin4 wiped, joins cleanly"
wipe 4
check "join admin4" "$(join 4 1)" done
whole 1 4
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
