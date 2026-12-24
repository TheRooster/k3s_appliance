#!/usr/bin/env bash
# Feature 4 (apps of node pools), on the Debian test cluster. Deploys the repository, then checks the app and
# manifest API: creation, refusals, order, one manifest applied with kubectl, busy refusals, deletion.
# SKIP_DEPLOY=1 skips the deploy. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }   # METHOD PATH BODY: the status code
get() { api -X "$1" -d "${3:-}" "$U$2"; }                                    # METHOD PATH BODY: the body
field() { python3 -c "import json,sys; d = json.load(sys.stdin); print($1)"; }
body() { python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$1"; }
state() { sql "select state from manifests where app = '$1' and name = '$2'"; }
wait_state() { wait_until 180 "$1/$2 is $3" "[ \"\$(state $1 $2)\" = $3 ]"; }
NS=$'apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n'
CM=$'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: cm, namespace: shop}\ndata: {a: b}\n'
DEPLOY='apiVersion: apps/v1
kind: Deployment
metadata: {name: web, namespace: shop}
spec:
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      containers:
        - {name: web, image: nginx}
'
# The test leaves no object and no row behind.
cleanup() {
  sql "delete from manifests; delete from apps; delete from node_ops where kind in ('apply_manifest', 'delete_manifest', 'deploy_app', 'delete_app');
       delete from node_pools where name = 'mtest'" >/dev/null
  vm 1 "sudo k3s kubectl delete ns shop stack-ns whole-ns --ignore-not-found --wait=false" >/dev/null
  wait_until 120 "namespaces gone" "! vm 1 'sudo k3s kubectl get ns shop -o name' && ! vm 1 'sudo k3s kubectl get ns stack-ns -o name'" >/dev/null
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
cleanup

echo "=== apps"
check "migration head" "$(sql 'select version_num from alembic_version')" 0022
check "pool for the test" "$(call POST /api/pools '{"name": "mtest", "labels": {"t": "1"}}')" 201
check "create the app" "$(call POST /api/apps '{"name": "site", "pool": "mtest"}')" 201
check "the app is idle" "$(get GET /api/apps | field "[(a['state'], a['pool'], a['manifests']) for a in d['apps']]")" "[('idle', 'mtest', [])]"
check "duplicate app" "$(call POST /api/apps '{"name": "site"}')" 409
check "bad app name" "$(call POST /api/apps '{"name": "Bad_Name"}')" 400
check "unknown pool" "$(call POST /api/apps '{"name": "x", "pool": "nope"}')" 400
check "a cluster app" "$(call POST /api/apps '{"name": "plain", "pool": null}')" 201
check "pool delete refused while apps use it" "$(call DELETE /api/pools/mtest)" 409
check "deploy of an app with no manifest" "$(call POST /api/apps/site/deploy)" 409
check "deploy of an unknown app" "$(call POST /api/apps/nope/deploy)" 404
check "manifest in an unknown app" "$(call PUT /api/apps/nope/manifests/x "$(body "$NS")")" 404

echo "=== manifests of an app"
check "first manifest" "$(get PUT /api/apps/site/manifests/a-ns "$(body "$NS")" | field "(d['manifest']['state'], d['manifest']['position'])")" "('checking', 0)"
wait_state site a-ns applied
check "the namespace exists" "$(vm 1 'sudo k3s kubectl get ns shop -o name')" namespace/shop
check "content kept as typed" "$(get GET /api/apps/site/manifests/a-ns | field "d['manifest']['content'] == '''$NS'''")" True
check "second manifest" "$(call PUT /api/apps/site/manifests/b-cm "$(body "$CM")")" 200
wait_state site b-cm applied
check "third manifest with pods" "$(call PUT /api/apps/site/manifests/c-web "$(body "$DEPLOY")")" 200
wait_state site c-web applied
check "the pods select the pool of the app" "$(vm 1 "sudo k3s kubectl -n shop get deploy web -o jsonpath='{.spec.template.spec.nodeSelector}'")" '{"appliance/pool":"mtest"}'
check "the app keeps the manifests in order" "$(get GET /api/apps | field "[m['name'] for a in d['apps'] if a['name'] == 'site' for m in a['manifests']]")" "['a-ns', 'b-cm', 'c-web']"
check "bad yaml" "$(call PUT /api/apps/site/manifests/x "$(body 'a: [')")" 400
check "privileged pod" "$(call PUT /api/apps/site/manifests/x "$(body "${DEPLOY/image: nginx\}/image: nginx, securityContext: \{privileged: true\}\}}")")" 400
check "another pool selector" "$(call PUT /api/apps/site/manifests/x "$(body "${DEPLOY/spec:
      containers/spec:
      nodeSelector: {appliance/pool: other}
      containers}")")" 400
check "a HelmChart" "$(call PUT /api/apps/site/manifests/x "$(body $'apiVersion: helm.cattle.io/v1\nkind: HelmChart\nmetadata: {name: x, namespace: kube-system}\nspec: {chart: x}\n')")" 400
check "the k3s helm controller is off" "$(for n in 1 2; do vm $n 'sudo grep -c "^disable-helm-controller: true" /etc/rancher/k3s/config.yaml'; done | tr -d '\n')" 11
check "bad manifest name" "$(call PUT /api/apps/site/manifests/Bad_Name "$(body "$NS")")" 400
check "nothing stored for refusals" "$(sql "select count(*) from manifests")" 3
BAD="${DEPLOY/spec:/spec:
  replicas: many}"
check "a server side error" "$(call PUT /api/apps/site/manifests/c-web "$(body "$BAD")")" 200
wait_state site c-web invalid
check "the message names the dry run" "$(sql "select message like '%server side dry run failed%' from manifests where name = 'c-web'")" t
check "the applied deployment stays" "$(vm 1 'sudo k3s kubectl -n shop get deploy web -o name')" deployment.apps/web
check "a fixed manifest is applied again" "$(call PUT /api/apps/site/manifests/c-web "$(body "$DEPLOY")")" 200
wait_state site c-web applied

echo "=== order"
check "order with a missing name" "$(call POST /api/apps/site/order '{"names": ["a-ns", "b-cm"]}')" 400
check "order with an unknown name" "$(call POST /api/apps/site/order '{"names": ["a-ns", "b-cm", "x"]}')" 400
check "order of an unknown app" "$(call POST /api/apps/nope/order '{"names": []}')" 404
check "new order" "$(get POST /api/apps/site/order '{"names": ["c-web", "b-cm", "a-ns"]}' | field "d['names']")" "['c-web', 'b-cm', 'a-ns']"
check "the list follows the order" "$(get GET /api/apps | field "[m['name'] for a in d['apps'] if a['name'] == 'site' for m in a['manifests']]")" "['c-web', 'b-cm', 'a-ns']"
check "back to the first order" "$(call POST /api/apps/site/order '{"names": ["a-ns", "b-cm", "c-web"]}')" 200

echo "=== busy refusals and counts"
sql "insert into node_ops (kind, target, controller, state, created_by) values ('apply_manifest', 'manifest:site/c-web', 'x', 'running', 'test')" >/dev/null
check "save while an operation is open" "$(call PUT /api/apps/site/manifests/c-web "$(body "$DEPLOY")")" 409
check "order while an operation is open" "$(call POST /api/apps/site/order '{"names": ["a-ns", "b-cm", "c-web"]}')" 409
check "deploy while an operation is open" "$(call POST /api/apps/site/deploy)" 409
check "delete a manifest while an operation is open" "$(call DELETE "/api/apps/site/manifests/c-web?objects=true")" 409
check "delete the app while an operation is open" "$(call DELETE /api/apps/site)" 409
sql "update node_ops set state = 'done' where controller = 'x'" >/dev/null
check "apps page has the apps panel" "$(api $U/ui/apps/ | grep -c 'id="apps"')" 1
check "apps page has the app form" "$(api $U/ui/apps/ | grep -c 'id="app-form"')" 1
check "apps script uses the app routes" "$(api $U/ui/apps.js | grep -c '/api/apps' | awk '{ print ($1 >= 1) }')" 1
check "nodes page has no apps panel" "$(api $U/ui/nodes/ | grep -c 'id="apps"')" 0
check "nodes script does not use the app routes" "$(api $U/ui/nodes.js | grep -c '/api/apps')" 0
check "the header links to the apps page" "$(api $U/ui/common.js | grep -c '"/ui/apps/"')" 1
check "dashboard filters the workers by pool" "$(api $U/ui/ | grep -c 'id="pool-tabs"')" 1
check "status counts the apps of a pool" "$(get GET /api/status | field "[p['apps'] for p in d['pools'] if p['name'] == 'mtest'][0]")" 1
check "status counts the apps of the cluster" "$(get GET /api/status | field "d['cluster_apps']")" 1

echo "=== deletion"
check "delete one manifest without objects" "$(call DELETE /api/apps/site/manifests/b-cm)" 204
check "its config map stays" "$(vm 1 'sudo k3s kubectl -n shop get cm cm -o name')" configmap/cm
check "delete one manifest with objects" "$(call DELETE "/api/apps/site/manifests/c-web?objects=true")" 202
wait_until 180 "c-web row removed" "[ \"\$(sql \"select count(*) from manifests where name = 'c-web'\")\" = 0 ]"
check "its deployment is gone" "$(vm 1 'sudo k3s kubectl -n shop get deploy web -o name 2>&1 | grep -c NotFound')" 1
check "unknown manifest" "$(call GET /api/apps/site/manifests/nope)" 404
check "unknown manifest delete" "$(call DELETE /api/apps/site/manifests/nope)" 404
check "delete the app without objects" "$(call DELETE /api/apps/site)" 204
check "its rows are gone" "$(sql "select count(*) from manifests")" 0
check "its namespace stays" "$(vm 1 'sudo k3s kubectl get ns shop -o name')" namespace/shop
check "delete the cluster app" "$(call DELETE /api/apps/plain)" 204
check "pool delete works now" "$(call DELETE /api/pools/mtest)" 204

echo "=== deploy of an app"
# The admin nodes carry the control plane taint, so the pods tolerate it. The pause image is on the nodes already.
S_NS=$'apiVersion: v1\nkind: Namespace\nmetadata: {name: stack-ns}\n'
S_PVC=$'apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata: {name: data, namespace: stack-ns}\nspec:\n  accessModes: [ReadWriteOnce]\n  resources: {requests: {storage: 1Gi}}\n'
S_WEB='apiVersion: apps/v1
kind: Deployment
metadata: {name: web, namespace: stack-ns}
spec:
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      tolerations: [{operator: Exists}]
      containers:
        - {name: web, image: "rancher/mirrored-pause:3.10.2", imagePullPolicy: IfNotPresent}
'
S_SVC=$'apiVersion: v1\nkind: Service\nmetadata: {name: web, namespace: stack-ns}\nspec:\n  selector: {app: web}\n  ports: [{port: 80}]\n'
appstate() { sql "select state from apps where name = 'stack'"; }
check "the app" "$(call POST /api/apps '{"name": "stack"}')" 201
for pair in "1-ns:S_NS" "2-pvc:S_PVC" "3-web:S_WEB" "4-svc:S_SVC"; do
  m=${pair%%:*}; v=${pair##*:}
  check "save $m" "$(call PUT /api/apps/stack/manifests/$m "$(body "${!v}")")" 200
  wait_state stack "$m" applied
done
# A save applies one manifest and does not wait for the rollout, so the pod needs a moment.
wait_until 180 "the deployment is ready" "[ \"\$(vm 1 \"sudo k3s kubectl -n stack-ns get deploy web -o jsonpath='{.status.readyReplicas}'\")\" = 1 ]"
vm 1 "sudo k3s kubectl delete ns stack-ns --wait=true" >/dev/null
check "the namespace is gone" "$(vm 1 'sudo k3s kubectl get ns stack-ns -o name 2>&1 | grep -c NotFound')" 1
check "deploy" "$(call POST /api/apps/stack/deploy)" 202
check "the app is deploying" "$(appstate)" deploying
wait_until 300 "stack deployed" "[ \"\$(appstate)\" = deployed ]"
check "the objects came back in order" "$(vm 1 "sudo k3s kubectl -n stack-ns get pvc,deploy,svc -o name | sort | tr '\n' ' '")" "deployment.apps/web persistentvolumeclaim/data service/web "
check "the rollout was waited for" "$(vm 1 "sudo k3s kubectl -n stack-ns get deploy web -o jsonpath='{.status.readyReplicas}'")" 1
check "every manifest is applied" "$(sql "select string_agg(state, ',' order by position) from manifests where app = 'stack'")" "applied,applied,applied,applied"
check "no message on the app" "$(sql "select coalesce(message, 'none') from apps where name = 'stack'")" none
check "the operation ended done" "$(sql "select state from node_ops where kind = 'deploy_app' order by op_id desc limit 1")" done

echo "=== a failure in the middle stops the deploy"
check "break the third manifest" "$(call PUT /api/apps/stack/manifests/3-web "$(body "${S_WEB/spec:/spec:
  replicas: many}")")" 200
wait_state stack 3-web invalid
vm 1 "sudo k3s kubectl -n stack-ns delete svc web" >/dev/null
check "deploy again" "$(call POST /api/apps/stack/deploy)" 202
wait_until 300 "stack failed" "[ \"\$(appstate)\" = failed ]"
check "the app message names the manifest" "$(sql "select message like 'manifest 3-web:%' from apps where name = 'stack'")" t
check "the manifests before it are applied" "$(sql "select string_agg(state, ',' order by position) from manifests where app = 'stack'")" "applied,applied,invalid,applied"
check "the manifest after it was not applied" "$(vm 1 "sudo k3s kubectl -n stack-ns get svc web -o name 2>&1 | grep -c NotFound")" 1
check "the operation ended failed" "$(sql "select state from node_ops where kind = 'deploy_app' order by op_id desc limit 1")" failed
check "fix the manifest" "$(call PUT /api/apps/stack/manifests/3-web "$(body "$S_WEB")")" 200
wait_state stack 3-web applied
check "deploy once more" "$(call POST /api/apps/stack/deploy)" 202
wait_until 300 "stack deployed again" "[ \"\$(appstate)\" = deployed ]"
check "the service is back" "$(vm 1 "sudo k3s kubectl -n stack-ns get svc web -o name")" service/web

echo "=== an app created with its manifests"
new_app() { python3 -c "import json,sys; a = sys.argv[1:]; print(json.dumps({'name': 'whole', 'manifests': [dict(zip(('name', 'type', 'content'), a[i:i+3])) for i in range(0, len(a), 3)]}))" "$@"; }
W_NS=${S_NS//stack-ns/whole-ns}; W_WEB=${S_WEB//stack-ns/whole-ns}
check "a type that the YAML does not hold" "$(call POST /api/apps "$(new_app ns Namespace "$W_NS" web Service "$W_WEB")")" 400
check "nothing stored for a refusal" "$(sql "select count(*) from apps where name = 'whole'")" 0
check "create with manifests" "$(call POST /api/apps "$(new_app ns Namespace "$W_NS" web Deployment "$W_WEB")")" 201
wait_until 300 "whole deployed" "[ \"\$(sql \"select state from apps where name = 'whole'\")\" = deployed ]"
check "its manifests in order" "$(sql "select string_agg(name || ' ' || type || ' ' || state, ',' order by position) from manifests where app = 'whole'")" "ns Namespace applied,web Deployment applied"
check "delete it with objects" "$(call DELETE "/api/apps/whole?objects=true")" 202
wait_until 300 "whole removed" "[ \"\$(sql \"select count(*) from apps where name = 'whole'\")\" = 0 ]"

echo "=== delete of an app with its objects"
check "delete with objects" "$(call DELETE "/api/apps/stack?objects=true")" 202
check "the app is deleting" "$(appstate)" deleting
check "no save while deleting" "$(call PUT /api/apps/stack/manifests/5-x "$(body "$S_NS")")" 409
wait_until 300 "stack row removed" "[ \"\$(sql \"select count(*) from apps where name = 'stack'\")\" = 0 ]"
check "its manifests are gone" "$(sql "select count(*) from manifests where app = 'stack'")" 0
check "its namespace is gone" "$(vm 1 'sudo k3s kubectl get ns stack-ns -o name 2>&1 | grep -c NotFound')" 1
check "the operation ended done" "$(sql "select state from node_ops where kind = 'delete_app' order by op_id desc limit 1")" done
cleanup
echo "=== APPSTEST END"
