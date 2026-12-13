#!/usr/bin/env bash
# Feature 4 (manifests per node pool), on the Debian test cluster. Deploys the repository, then checks the
# manifest API: stored text, refusals, queued checks, deletion rules. SKIP_DEPLOY=1 skips the deploy.
# Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }   # METHOD PATH BODY: the status code
get() { api -X "$1" -d "${3:-}" "$U$2"; }                                    # METHOD PATH BODY: the body
field() { python3 -c "import json,sys; d = json.load(sys.stdin); print($1)"; }
# A manifest body: JSON with the YAML as one string.
body() { python3 -c "import json,sys; print(json.dumps({'pool': (sys.argv[1] or None), 'content': sys.argv[2]}))" "$1" "$2"; }
DEPLOY='apiVersion: apps/v1
kind: Deployment
metadata: {name: web}
spec:
  template:
    spec:
      containers:
        - {name: web, image: nginx}
'
cleanup() { sql "delete from manifests; delete from node_ops where kind in ('check_manifest', 'delete_manifest');
                 delete from node_pools where name = 'mtest'" >/dev/null; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
cleanup

echo "=== storage and refusals"
check "migration head" "$(sql 'select version_num from alembic_version')" 0015
check "pool for the test" "$(call POST /api/pools '{"name": "mtest", "labels": {"t": "1"}}')" 201
check "cluster manifest stored" "$(call PUT /api/manifests/ns "$(body '' $'apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n')")" 200
check "pool manifest stored" "$(get PUT /api/manifests/web "$(body mtest "$DEPLOY")" | field "d['manifest']['state']")" checking
check "content kept as typed" "$(get GET /api/manifests/web | field "d['manifest']['content'] == '''$DEPLOY'''" )" True
check "applied stays empty before a check" "$(sql "select applied is null from manifests where name = 'web'")" t
check "a check was queued" "$(sql "select count(*) from node_ops where kind = 'check_manifest' and target = 'manifest:web'")" 1
check "list has both" "$(get GET /api/manifests | field "[m['name'] for m in d['manifests']]")" "['ns', 'web']"
check "unknown pool" "$(call PUT /api/manifests/x "$(body nope "$DEPLOY")")" 400
check "bad name" "$(call PUT /api/manifests/Bad_Name "$(body '' "$DEPLOY")")" 400
check "bad yaml" "$(call PUT /api/manifests/x "$(body '' 'a: [')")" 400
check "privileged pod" "$(call PUT /api/manifests/x "$(body '' "${DEPLOY/image: nginx\}/image: nginx, securityContext: \{privileged: true\}\}}")")" 400
check "host network" "$(call PUT /api/manifests/x "$(body '' "${DEPLOY/spec:
      containers/spec:
      hostNetwork: true
      containers}")")" 400
check "nothing stored for refusals" "$(sql "select count(*) from manifests")" 2
check "unknown manifest" "$(call GET /api/manifests/nope)" 404
check "unknown manifest delete" "$(call DELETE /api/manifests/nope)" 404

echo "=== the join service sees the check"
# No handler runs the check before step 2, so the operation ends as failed. It must not block anything.
wait_until 120 "check operation finished" "[ \"\$(sql \"select count(*) from node_ops where kind = 'check_manifest' and state in ('requested', 'running')\")\" = 0 ]"
check "the service still runs" "$(vm 1 'systemctl is-active k8s-admin-join')" active

echo "=== a pool with manifests stays"
check "pool delete refused" "$(call DELETE /api/pools/mtest)" 409
check "save again after the check" "$(call PUT /api/manifests/web "$(body mtest "$DEPLOY")")" 200
# The join service has no handler yet and ends a check within seconds, so an open one is made by hand.
wait_until 120 "second check finished" "[ \"\$(sql \"select count(*) from node_ops where kind = 'check_manifest' and state in ('requested', 'running')\")\" = 0 ]"
sql "insert into node_ops (kind, target, controller, state, created_by) values ('check_manifest', 'manifest:web', 'x', 'running', 'test')" >/dev/null
check "save while an operation is open" "$(call PUT /api/manifests/web "$(body mtest "$DEPLOY")")" 409
sql "update manifests set applied = 'x' where name = 'web'" >/dev/null
check "delete with objects while an operation is open" "$(call DELETE "/api/manifests/web?objects=true")" 409
sql "update node_ops set state = 'done' where target = 'manifest:web'" >/dev/null
check "delete with objects" "$(call DELETE "/api/manifests/web?objects=true")" 202
check "state is deleting" "$(sql "select state from manifests where name = 'web'")" deleting
wait_until 120 "delete operation finished" "[ \"\$(sql \"select count(*) from node_ops where kind = 'delete_manifest' and state in ('requested', 'running')\")\" = 0 ]"
check "a manifest that is being deleted cannot be saved" "$(call PUT /api/manifests/web "$(body mtest "$DEPLOY")")" 409
echo "=== deletion"
check "delete without objects" "$(call DELETE /api/manifests/ns)" 204
sql "delete from manifests where name = 'web'" >/dev/null
check "none left" "$(sql "select count(*) from manifests")" 0
check "pool delete works now" "$(call DELETE /api/pools/mtest)" 204
cleanup
echo "=== MANIFESTSTEST END"
