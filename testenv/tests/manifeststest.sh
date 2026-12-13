#!/usr/bin/env bash
# Feature 4 (manifests per node pool), on the Debian test cluster. Deploys the repository, then checks the
# manifest API: stored text, refusals, dry run and kubectl apply, deletion rules. SKIP_DEPLOY=1 skips the deploy.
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
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      containers:
        - {name: web, image: nginx}
'
# The test leaves no object behind.
cleanup() {
  sql "delete from manifests; delete from node_ops where kind in ('apply_manifest', 'delete_manifest');
       delete from node_pools where name = 'mtest'" >/dev/null
  vm 1 "sudo k3s kubectl delete ns shop mtest-ns --ignore-not-found --wait=false; sudo k3s kubectl delete deploy web --ignore-not-found" >/dev/null
  wait_until 120 "test namespaces gone" "! vm 1 'sudo k3s kubectl get ns shop mtest-ns -o name'" >/dev/null
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
cleanup

echo "=== storage and refusals"
check "migration head" "$(sql 'select version_num from alembic_version')" 0016
check "pool for the test" "$(call POST /api/pools '{"name": "mtest", "labels": {"t": "1"}}')" 201
check "cluster manifest stored" "$(call PUT /api/manifests/ns "$(body '' $'apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n')")" 200
check "pool manifest stored" "$(get PUT /api/manifests/web "$(body mtest "$DEPLOY")" | field "d['manifest']['state']")" checking
check "content kept as typed" "$(get GET /api/manifests/web | field "d['manifest']['content'] == '''$DEPLOY'''" )" True
check "an apply was queued" "$(sql "select count(*) from node_ops where kind = 'apply_manifest' and target = 'manifest:web'")" 1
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

echo "=== the join service applies the manifests"
state() { sql "select state from manifests where name = '$1'"; }
wait_state() { wait_until 180 "$1 is $2" "[ \"\$(state $1)\" = $2 ]"; }
wait_state ns applied
wait_state web applied
check "applied text has the pool selector" "$(sql "select applied like '%appliance/pool: mtest%' from manifests where name = 'web'")" t
check "cluster manifest has none" "$(sql "select applied like '%appliance/pool%' from manifests where name = 'ns'")" f
check "apply operations are done" "$(sql "select count(*) from node_ops where kind = 'apply_manifest' and state <> 'done'")" 0
GOOD=$(sql "select md5(applied) from manifests where name = 'web'")
check "namespace shop exists" "$(vm 1 'sudo k3s kubectl get ns shop -o name')" namespace/shop
check "the deployment exists" "$(vm 1 'sudo k3s kubectl get deploy web -o name')" deployment.apps/web
check "its pods select the pool" "$(vm 1 "sudo k3s kubectl get deploy web -o jsonpath='{.spec.template.spec.nodeSelector}'")" '{"appliance/pool":"mtest"}'
check "k3s has no addon record" "$(vm 1 'sudo k3s kubectl -n kube-system get addons -o name | grep -c appliance-manifest')" 0
check "the k3s manifest directory has no appliance file" "$(vm 1 'sudo ls /var/lib/rancher/k3s/server/manifests | grep -c appliance-manifest')" 0

NSCM=$'apiVersion: v1\nkind: Namespace\nmetadata: {name: mtest-ns}\n---\napiVersion: v1\nkind: ConfigMap\nmetadata: {name: cm, namespace: mtest-ns}\ndata: {a: b}\n'
check "namespace and its object" "$(call PUT /api/manifests/nscm "$(body '' "$NSCM")")" 200
wait_state nscm applied
check "the config map exists" "$(vm 1 'sudo k3s kubectl -n mtest-ns get cm cm -o name')" configmap/cm

BAD="${DEPLOY/spec:/spec:
  replicas: many}"
check "server side error: replicas" "$(call PUT /api/manifests/web "$(body mtest "$BAD")")" 200
wait_state web invalid
check "the message names the dry run" "$(sql "select message like '%server side dry run failed%' from manifests where name = 'web'")" t
check "the last good text stays" "$(sql "select md5(applied) from manifests where name = 'web'")" "$GOOD"
check "the applied deployment stays" "$(vm 1 'sudo k3s kubectl get deploy web -o name')" deployment.apps/web
check "unknown kind fails the dry run" "$(call PUT /api/manifests/nokind "$(body '' $'apiVersion: example.com/v1\nkind: Nothing\nmetadata: {name: x}\n')")" 200
wait_state nokind invalid
check "a fixed manifest is applied again" "$(call PUT /api/manifests/web "$(body mtest "$DEPLOY")")" 200
wait_state web applied

echo "=== a pool with manifests stays"
check "pool delete refused" "$(call DELETE /api/pools/mtest)" 409
check "status counts the pool manifests" "$(get GET /api/status | field "[p['manifests'] for p in d['pools'] if p['name'] == 'mtest'][0]")" 1
check "status counts the cluster manifests" "$(get GET /api/status | field "d['cluster_manifests']")" 3
check "admin page has the manifests form" "$(api $U/ui/admin/ | grep -c 'id="manifest-form"')" 1
check "admin script loads manifests" "$(api $U/ui/admin.js | grep -c 'loadManifests' | awk '{ print ($1 >= 1) }')" 1
check "dashboard shows manifest counts" "$(api $U/ui/dashboard.js | grep -c 'cluster_manifests')" 1
sql "insert into node_ops (kind, target, controller, state, created_by) values ('apply_manifest', 'manifest:web', 'x', 'running', 'test')" >/dev/null
check "save while an operation is open" "$(call PUT /api/manifests/web "$(body mtest "$DEPLOY")")" 409
check "delete with objects while an operation is open" "$(call DELETE "/api/manifests/web?objects=true")" 409
sql "update node_ops set state = 'done' where target = 'manifest:web' and controller = 'x'" >/dev/null

echo "=== deletion"
# The delete operation is quick, so a manifest in the state deleting is made by hand.
check "a spare manifest" "$(call PUT /api/manifests/spare "$(body '' $'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: spare}\n')")" 200
wait_state spare applied
sql "update manifests set state = 'deleting' where name = 'spare'" >/dev/null
check "a manifest that is being deleted cannot be saved" "$(call PUT /api/manifests/spare "$(body '' $'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: spare}\n')")" 409
sql "delete from manifests where name = 'spare'" >/dev/null
vm 1 "sudo k3s kubectl delete cm spare --ignore-not-found" >/dev/null
check "delete without objects" "$(call DELETE /api/manifests/nokind)" 204
check "delete with objects" "$(call DELETE "/api/manifests/web?objects=true")" 202
wait_until 240 "web row removed" "[ \"\$(sql \"select count(*) from manifests where name = 'web'\")\" = 0 ]"
check "the delete operation is done" "$(sql "select state from node_ops where kind = 'delete_manifest' order by op_id desc limit 1")" "done"
check "delete the namespace manifest with objects" "$(call DELETE "/api/manifests/nscm?objects=true")" 202
wait_until 180 "nscm row removed" "[ \"\$(sql \"select count(*) from manifests where name = 'nscm'\")\" = 0 ]"
wait_until 180 "namespace mtest-ns and its config map are gone" "! vm 1 'sudo k3s kubectl get ns mtest-ns -o name'"
check "the same manifest again" "$(call PUT /api/manifests/nscm "$(body '' "$NSCM")")" 200
wait_state nscm applied
check "the config map exists again" "$(vm 1 'sudo k3s kubectl -n mtest-ns get cm cm -o name')" configmap/cm
check "delete it with objects again" "$(call DELETE "/api/manifests/nscm?objects=true")" 202
wait_until 180 "second nscm row removed" "[ \"\$(sql \"select count(*) from manifests where name = 'nscm'\")\" = 0 ]"
wait_until 180 "namespace mtest-ns gone again" "! vm 1 'sudo k3s kubectl get ns mtest-ns -o name'"
check "delete the cluster manifest without objects" "$(call DELETE /api/manifests/ns)" 204
check "its namespace stays in the cluster" "$(vm 1 'sudo k3s kubectl get ns shop -o name')" namespace/shop
check "the deployment is gone" "$(vm 1 'sudo k3s kubectl get deploy web -o name 2>&1 | grep -c NotFound')" 1
check "none left" "$(sql "select count(*) from manifests")" 0
check "pool delete works now" "$(call DELETE /api/pools/mtest)" 204
cleanup
echo "=== MANIFESTSTEST END"
