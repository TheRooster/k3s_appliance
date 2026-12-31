#!/usr/bin/env bash
# Feature 3 (node pools), on the Debian test cluster (admin1, admin2). Deploys the repository, then
# checks the pool API, matching, hostnames per pool, pool labels on a booted worker, relabelling of a
# running worker, mount suggestions with a disk named by serial, and bulk assignment. The worker VM gets a
# blank data disk with the serial TESTDISK1. Stops at the first failure. SKIP_DEPLOY=1 skips the deploy.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
MAC=52:54:00:00:03:01
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }   # METHOD PATH BODY: the status code
get() { api -X "$1" -d "${3:-}" "$U$2"; }                                    # METHOD PATH BODY: the response body
field() { python3 -c "import json,sys; d = json.load(sys.stdin); print($1)"; }
lab() { vm 1 "sudo k3s kubectl get node $1 -o json" | field "d['metadata']['labels'].get('$2', '-')"; }
PK="node-restriction.kubernetes.io/appliance-pool"  # set by node-sync, never by a kubelet
ARCH=$(vm 1 'uname -m'); [ "$ARCH" = aarch64 ] && ARCH=arm64
wait_op() { wait_until 600 "relabel op $1" "[ \"\$(sql 'select state from node_ops where op_id = $1')\" = done ]" >&2; }
last_op() { sql "select max(op_id) from node_ops where kind = 'relabel_worker'"; }
fake() { sql "insert into worker_nodes (node_id, current_mac, status, hw_facts, last_seen_at, created_at, updated_at)
  values (gen_random_uuid(), '$1', 'pre_config', '$2', now(), now(), now()) returning node_id" | head -1; }
cleanup() {
  sql "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac::text like '02:f3:%');
       delete from worker_nodes where current_mac::text like '02:f3:%'" >/dev/null
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
cleanup
# The pools of a run that stopped early.
for pool in rack other bulk; do code -X DELETE $U/api/pools/$pool >/dev/null; done
sql "delete from node_ops where kind = 'relabel_worker'" >/dev/null

echo "=== migration and pool API"
check "migration head" "$(sql 'select version_num from alembic_version')" "$MIG_HEAD"
check "default pool has no rules" "$(sql "select rules::text from node_pools where name = 'kube'")" '{}'
check "reserved label refused" "$(call POST /api/pools '{"name": "bad", "labels": {"kubernetes.io/role": "x"}}')" 400
check "unknown rule refused" "$(call POST /api/pools '{"name": "bad", "rules": {"colour": "red"}}')" 400
check "create rack" "$(call POST /api/pools '{"name": "rack", "labels": {"rack": "a1", "tier": "gold"}, "rules": {"model_contains": "qemu"}, "mounts": [{"mountpoint": "/data", "fstype": "ext4", "min_size_gib": 0.5, "max_size_gib": 5}]}')" 201
check "create other" "$(call POST /api/pools '{"name": "other", "rules": {"min_cpu_cores": 1}}')" 201
check "duplicate name" "$(call POST /api/pools '{"name": "rack"}')" 409
check "edit unknown pool" "$(call PUT /api/pools/nope '{}')" 404
check "default pool cannot be deleted" "$(call DELETE /api/pools/kube '')" 409

echo "=== a worker with a data disk"
# A worker from an earlier test is deprovisioned through the API (drain, power off, rows and k3s node deleted).
OLD=$(row node_id)
[ -z "$OLD" ] || [ "$(row status)" != active ] || deprovision "$OLD"
off_worker ""
# A data disk from an earlier run holds a file system. The test needs a blank one.
rm -f $S/worker-data*.qcow2
sql "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac = '$MAC');
     delete from worker_nodes where current_mac = '$MAC'" >/dev/null
WORKER_DISK=1 $T worker
wait_until 1500 "worker known" "[ -n \"\$(row node_id)\" ]"
ID=$(row node_id)
wait_until 900 "worker IP reported" "[ -n \"\$(row \"hw_facts ->> 'ip'\")\" ]"
check "model reported" "$(row "hw_facts ->> 'model'" | cut -c1-4)" QEMU
# An aarch64 test worker also has the FAT disk of its iPXE binary, so the data disk is found by its serial.
D1="(select d from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'serial' = 'TESTDISK1')"
check "disk identified by serial" "$(row "$D1 ->> 'serial'")" TESTDISK1
check "disk size" "$(row "$D1 ->> 'size_bytes'")" 1073741824
check "disk type reported" "$(row "$D1 ? 'rotational'")" t
check "display adapter reported" "$(row "hw_facts -> 'gpus' -> 0 ->> 'slot'" | cut -c1-5)" 0000:
check "a virtual adapter is not discrete" "$(row "hw_facts -> 'gpus' -> 0 ->> 'discrete'")" false
matches() { get GET /api/nodes | field "[n['pool_matches'] for n in d['nodes'] if n['node_id'] == '$ID'][0]"; }
check "two pools match: the operator chooses" "$(matches)" "['other', 'rack']"
check "narrow the other pool" "$(call PUT /api/pools/other '{"rules": {"min_cpu_cores": 99}}')" 200
check "one pool matches" "$(matches)" "['rack']"
check "rule: no discrete GPU" "$(call PUT /api/pools/other '{"rules": {"discrete_gpu": false}}')" 200
check "a node without a discrete GPU matches" "$(matches)" "['other', 'rack']"
check "rule: discrete GPU" "$(call PUT /api/pools/other '{"rules": {"discrete_gpu": true}}')" 200
check "a node without a discrete GPU does not match" "$(matches)" "['rack']"
check "rule: GPU make" "$(call PUT /api/pools/other '{"rules": {"gpu_contains": "nvidia"}}')" 200
check "no NVIDIA card here" "$(matches)" "['rack']"
check "suggested mount" "$(get GET "/api/nodes/$ID/suggest-mounts?pool=rack" '' | field "d['mounts'][0]['disk'] + ' ' + d['mounts'][0]['mountpoint'] + ' ' + d['mounts'][0]['fstype']")" "serial:TESTDISK1 /data ext4"
check "a device name is refused" "$(call PUT /api/nodes/$ID/pre-config '{"pool": "rack", "mounts": [{"disk": "vda", "mountpoint": "/data"}]}')" 400
check "unknown pool refused" "$(call PUT /api/nodes/$ID/pre-config '{"pool": "nope", "mounts": []}')" 400
check "pre-config in pool rack" "$(call PUT /api/nodes/$ID/pre-config '{"pool": "rack", "mounts": [{"disk": "serial:TESTDISK1", "mountpoint": "/data", "fstype": "ext4"}]}')" 200
check "hostname from the pool" "$(sql "select label from worker_nodes where node_id = '$ID'")" rack-1
check "pool stored" "$(sql "select pool from worker_nodes where node_id = '$ID'")" rack
check "delete refused while the pool has nodes" "$(call DELETE /api/pools/rack '')" 409
check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
wait_until 1800 "worker active and Ready" "[ \"\$(row \"status || ' ' || coalesce(k8s_ready::text, '')\")\" = 'active true' ]"
check "k3s node name" "$(vm 1 'sudo k3s kubectl get node rack-1 --no-headers -o name')" node/rack-1
check "label rack" "$(lab rack-1 rack)" a1
check "label tier" "$(lab rack-1 tier)" gold
wait_until 90 "label pool, from node-sync" "[ \"\$(lab rack-1 $PK)\" = rack ]"
check "no kubelet pool label" "$(lab rack-1 appliance/pool)" -
check "booted name stored" "$(row k8s_name)" rack-1
check "a kubelet may not set the pool label" "$(vm 1 "sudo k3s kubectl --kubeconfig /var/lib/rancher/k3s/agent/kubelet.kubeconfig label node admin1 $PK=rack 2>&1" | grep -c forbidden)" 1
vm 1 "sudo k3s kubectl label node admin2 $PK=rack" >/dev/null
wait_until 90 "node-sync removes a pool label from a node with no row" "[ \"\$(lab admin2 $PK)\" = - ]"
check "no boot script while the node is Ready" "$(vm 1 "curl -s -o /dev/null -w '%{http_code}' 'http://$(ip_of 1 1)/ipxe/node?mac=$MAC&arch=$ARCH'")" 409
check "label node id" "$(lab rack-1 appliance/node-id)" "$ID"
check "boot script mounted the disk" "$(grep -c -- '+ mount -t ext4 /dev/.* /data' $S/worker.log | awk '{ print ($1 >= 1) }')" 1
check "boot script wrote no failure" "$(grep -c '^failed:' $S/worker.log)" 0
check "applied labels recorded" "$(sql "select labels_applied::text from worker_nodes where node_id = '$ID'")" '{"rack": "a1", "tier": "gold"}'

echo "=== pool edit relabels the running worker"
check "edit labels" "$(get PUT /api/pools/rack '{"labels": {"rack": "a1", "zone": "z1"}, "rules": {"model_contains": "qemu"}, "mounts": []}' | field "d['relabel_queued']")" 1
OP=$(last_op); wait_op "$OP"
check "new label" "$(lab rack-1 zone)" z1
check "kept label" "$(lab rack-1 rack)" a1
check "removed label" "$(lab rack-1 tier)" -
check "applied labels follow" "$(sql "select labels_applied::text from worker_nodes where node_id = '$ID'")" '{"rack": "a1", "zone": "z1"}'

echo "=== moving the worker to another pool relabels it and keeps its name"
check "move to kube" "$(call PUT /api/nodes/$ID/pre-config '{"pool": "kube", "mounts": [{"disk": "serial:TESTDISK1", "mountpoint": "/data", "fstype": "ext4"}]}')" 200
check "name kept" "$(sql "select label from worker_nodes where node_id = '$ID'")" rack-1
OP=$(last_op); wait_op "$OP"
wait_until 90 "pool label" "[ \"\$(lab rack-1 $PK)\" = kube ]"
check "pool label removed" "$(lab rack-1 rack)" -
check "zone removed" "$(lab rack-1 zone)" -
check "operation shows the name" "$(sql "select target_name from node_ops where op_id = $OP")" rack-1
check "delete the empty pool" "$(call DELETE /api/pools/other '')" 204

echo "=== bulk assignment and names on rows that never boot"
login >/dev/null   # the session from the start of the test has expired by now
check "pool with a template" "$(call POST /api/pools '{"name": "bulk", "rules": {"min_disks": 1}, "mounts": [{"mountpoint": "/data", "ssd": true, "min_size_gib": 10}]}')" 201
N1=$(fake 02:f3:00:00:00:01 '{"disks": [{"name": "sda", "size_bytes": 53687091200, "rotational": false, "serial": "S1"}]}')
N2=$(fake 02:f3:00:00:00:02 '{"disks": [{"name": "sda", "size_bytes": 53687091200, "rotational": true, "serial": "S2"}]}')
N3=$(fake 02:f3:00:00:00:03 '{"disks": []}')
sql "update worker_nodes set pre_config = '{\"mounts\": []}' where node_id = '$N3'" >/dev/null
R=$(get POST /api/nodes/assign "{\"node_ids\": [\"$N1\", \"$N2\", \"$N3\", \"not-an-id\"], \"pool\": \"bulk\"}")
check "assigned count" "$(echo "$R" | field "[r['assigned'] for r in d['results']]")" "[True, False, False, False]"
check "assigned name" "$(echo "$R" | field "d['results'][0]['hostname']")" bulk-1
check "no disk fits" "$(echo "$R" | field "d['results'][1]['reason']")" "no disk fits the mount /data"
check "configured already" "$(echo "$R" | field "d['results'][2]['reason']")" "the node is configured already"
check "suggested mount stored" "$(sql "select pre_config -> 'mounts' -> 0 ->> 'disk' from worker_nodes where node_id = '$N1'")" serial:S1
BODY="{\"node_ids\": [\"$N1\"], \"pool\": \"nope\"}"
check "unknown pool for bulk" "$(call POST /api/nodes/assign "$BODY")" 400
check "rename on a pool change" "$(call PUT /api/nodes/$N1/pre-config '{"pool": "rack", "mounts": []}')" 200
check "name from the new pool" "$(sql "select label from worker_nodes where node_id = '$N1'")" rack-2
check "typed name survives a pool change" "$(call PUT /api/nodes/$N1/pre-config '{"pool": "bulk", "hostname": "special", "mounts": []}')" 200
check "a configured row is not renamed" "$(sql "select label from worker_nodes where node_id = '$N3'")" ""
check "typed name stored" "$(sql "select label from worker_nodes where node_id = '$N1'")" special
check "typed name stays on the next pool change" "$(call PUT /api/nodes/$N1/pre-config '{"pool": "rack", "mounts": []}')" 200
check "name unchanged" "$(sql "select label from worker_nodes where node_id = '$N1'")" special
cleanup

echo "=== removal, and the pools go away"
login >/dev/null
OP=$(api -X POST $U/api/nodes/$ID/deprovision | field "d['op_id']")
wait_until 1200 "removal $OP" "[ \"\$(sql 'select state from node_ops where op_id = $OP')\" = done ]"
check "delete rack" "$(call DELETE /api/pools/rack '')" 204
check "delete bulk" "$(call DELETE /api/pools/bulk '')" 204
check "only kube is left" "$(sql 'select count(*) from node_pools')" 1
echo "=== POOLSTEST END"
