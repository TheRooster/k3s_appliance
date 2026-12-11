#!/usr/bin/env bash
# Discovery limits: vendor and discovered time in the node list, node_sync deletes stale discovered
# rows (no pre-config, unseen 24 hours, no lease), and discovery refuses a new MAC at 256 waiting
# nodes. Uses rows written by SQL and posts from admin2 under a fake lease. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
C=/tmp/discocookie
post() { vm 2 "curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H 'Content-Type: application/json' -d '$2' http://10.10.0.3$1"; }
sql() { su_sql 1 "$1"; }
row() { sql "insert into worker_nodes (node_id, current_mac, status, hw_facts, pre_config, last_seen_at, created_at, updated_at)
  values (gen_random_uuid(), '$1', 'pre_config', '{}', $2, now() - interval '$3', now() - interval '$3', now())" >/dev/null; }
A3=10.10.0.3
lease() { sql "delete from lease4 where address = '$A3'::inet - '0.0.0.0'::inet; insert into lease4 (address, hwaddr, valid_lifetime, expire, subnet_id, state)
  values ('$A3'::inet - '0.0.0.0'::inet, decode('${1//:/}', 'hex'), 600, now() + interval '10 minutes', (select min(subnet_id) from lease4), 0)" >/dev/null; }
cleanup() { sql "delete from lease4 where address = '$A3'::inet - '0.0.0.0'::inet;
  delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac::text like '02:d0:%' or current_mac::text like '00:22:72:%');
  delete from worker_nodes where current_mac::text like '02:d0:%' or current_mac::text like '00:22:72:%'" >/dev/null; }
nodes() { check "login" "$(login)" 200 >&2; api $U/api/nodes; }
has() { sql "select count(*) from worker_nodes where current_mac = '$1'"; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
cleanup
check "a lease exists to copy the subnet from" "$(sql 'select count(*) > 0 from lease4')" t

echo "=== vendor and discovered time"
row 00:22:72:aa:bb:01 NULL "1 minute"
J=$(nodes)
check "vendor of a registered MAC" "$(echo "$J" | python3 -c 'import json,sys; print([n["vendor"] for n in json.load(sys.stdin)["nodes"] if n["current_mac"] == "00:22:72:aa:bb:01"][0])')" "American Micro-Fuel Device Corp."
check "vendor of the QEMU worker MAC" "$(echo "$J" | python3 -c 'import json,sys; print([n["vendor"] for n in json.load(sys.stdin)["nodes"] if n["current_mac"] == "52:54:00:00:03:01"][0])')" "locally administered, no vendor"
check "discovered time present" "$(echo "$J" | python3 -c 'import json,sys; print(all(n["created_at"] for n in json.load(sys.stdin)["nodes"]))')" True
check "discovery summary" "$(echo "$J" | python3 -c 'import json,sys; d = json.load(sys.stdin)["discovery"]; print(d["pending"], d["max_pending"], d["new_last_hour"] >= 1)')" "1 256 True"

echo "=== stale rows"
row 02:d0:00:00:00:01 NULL "25 hours"
row 02:d0:00:00:00:02 NULL "25 hours"
row 02:d0:00:00:00:03 "'{\"os\": \"alpine\", \"mounts\": []}'" "25 hours"
row 02:d0:00:00:00:04 NULL "23 hours"
sql "insert into worker_node_mac_history (node_id, mac, associated_at) select node_id, current_mac, now() from worker_nodes where current_mac = '02:d0:00:00:00:01'" >/dev/null
lease 02:d0:00:00:00:02
wait_until 120 "stale row deleted" "[ \"\$(has 02:d0:00:00:00:01)\" = 0 ]"
check "its MAC history deleted" "$(sql "select count(*) from worker_node_mac_history where mac = '02:d0:00:00:00:01'")" 0
check "stale row with a lease kept" "$(has 02:d0:00:00:00:02)" 1
check "stale row with a pre-config kept" "$(has 02:d0:00:00:00:03)" 1
check "row seen 23 hours ago kept" "$(has 02:d0:00:00:00:04)" 1
check "active worker kept" "$(has 52:54:00:00:03:01)" 1
check "cleanup logged" "$(for n in 1 2 3 4; do vm $n "sudo journalctl -u k8s-node-sync --since '-5 min' --no-pager"; done | grep -q 'stale discovered node(s): 02:d0:00:00:00:01' && echo yes)" yes
cleanup

echo "=== cap of 256 waiting nodes"
sql "insert into worker_nodes (node_id, current_mac, status, hw_facts, last_seen_at, created_at, updated_at)
  select gen_random_uuid(), ('02:d0:00:00:' || lpad(to_hex(i / 256), 2, '0') || ':' || lpad(to_hex(i % 256), 2, '0'))::macaddr,
  'pre_config', '{}', now(), now(), now() from generate_series(1, 256) i" >/dev/null
check "256 waiting" "$(sql "select count(*) from worker_nodes where status = 'pre_config' and pre_config is null")" 256
lease 02:d0:00:00:09:99
check "new MAC refused at the cap" "$(post /inventory/discover '{"mac": "02:d0:00:00:09:99"}')" 429
check "no row for it" "$(has 02:d0:00:00:09:99)" 0
check "refusal logged" "$(for n in 1 2 3 4; do vm $n "sudo journalctl -u k8s-admin-backend --since '-5 min' --no-pager"; done | grep -q 'discovery of 02:d0:00:00:09:99 refused: 256' && echo yes)" yes
check "UI says discovery is full" "$(nodes | python3 -c 'import json,sys; d = json.load(sys.stdin)["discovery"]; print(d["pending"] >= d["max_pending"])')" True
lease 02:d0:00:00:00:05
check "known MAC still refreshes at the cap" "$(post /inventory/discover '{"mac": "02:d0:00:00:00:05"}')" 200
sql "delete from worker_nodes where current_mac = '02:d0:00:00:00:06'" >/dev/null
lease 02:d0:00:00:09:99
check "new MAC accepted below the cap" "$(post /inventory/discover '{"mac": "02:d0:00:00:09:99"}')" 201
cleanup
check "test rows gone" "$(sql "select count(*) from worker_nodes where current_mac::text like '02:d0:%'")" 0
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
