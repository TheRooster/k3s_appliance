#!/usr/bin/env bash
# App manifests apply as the account appliance-app-applier (security review finding 1). Checks the rights of the
# account, the Pod Security label and the pod policy of an app namespace, a refused cluster-admin binding, an
# operator CRD with its ClusterRole, and the delete. Pods are checked with server side dry runs, so no worker is
# needed. Needs an installed cluster. Stops at the first failure and leaves no object behind.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }
body() { python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$1"; }
state() { sql "select state from manifests where app = 'op' and name = '$1'"; }
message() { sql "select message from manifests where app = 'op' and name = '$1'"; }
save() { check "save $1" "$(call PUT /api/apps/op/manifests/"$1" "$(body "$2")")" 200
  wait_until 120 "op/$1 is $3" "[ \"\$(state $1)\" = $3 ]"; }
K='sudo k3s kubectl'
A="$K --as system:serviceaccount:kube-system:appliance-app-applier"
can() { vm 1 "$A auth can-i $*"; }
cleanup() {
  sql "delete from manifests where app = 'op'; delete from apps where name = 'op';
       delete from node_ops where target like 'app:op%' or target like 'manifest:op/%' or target = 'namespace:optest';
       delete from namespaces where name = 'optest'" >/dev/null
  vm 1 "$K delete ns optest --ignore-not-found --wait=false; $K delete crd widgets.example.com --ignore-not-found;
        $K delete clusterrole op-widgets op-pods appliance-app-crd-widgets.example.com --ignore-not-found;
        $K delete clusterrolebinding op-admin --ignore-not-found; $K delete pv op-nfs --ignore-not-found" >/dev/null
  wait_until 120 "namespace optest gone" "! vm 1 '$K get ns optest -o name'" >/dev/null
}
POD=$'apiVersion: v1\nkind: Pod\nmetadata: {name: p, namespace: optest}\nspec:\n  containers: [{name: c, image: busybox}]\n'

check "login" "$(login)" 200
cleanup

echo "=== the applier account"
check "it reads Deployments in every namespace" "$(can list deployments --all-namespaces)" yes
check "it reads no Secret in kube-system" "$(can get secrets -n kube-system)" no
check "it creates no pod in kube-system" "$(can create pods -n kube-system)" no
check "it writes no PersistentVolume" "$(can create persistentvolumes)" no
check "it writes no webhook" "$(can create mutatingwebhookconfigurations)" no
check "it may not set an aggregationRule" "$(printf 'apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: op-agg}\naggregationRule: {clusterRoleSelectors: [{matchLabels: {kubernetes.io/bootstrapping: rbac-defaults}}]}\n' \
  | vm 1 "$A apply --dry-run=server -f - 2>&1" | grep -c forbidden)" 1

echo "=== an app namespace"
check "add namespace optest" "$(call POST /api/namespaces '{"name": "optest"}')" 201
check "create the cluster app op" "$(call POST /api/apps '{"name": "op", "namespace": "optest"}')" 201
save cfg $'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: cfg}\ndata: {a: b}\n' applied
check "Pod Security baseline" "$(vm 1 "$K get ns optest -o jsonpath='{.metadata.labels.pod-security\.kubernetes\.io/enforce}'")" baseline
check "the app namespace label" "$(vm 1 "$K get ns optest -o jsonpath='{.metadata.labels.appliance/app-namespace}'")" true
check "the applier holds every right in optest" "$(can create pods -n optest)" yes
PRIV=$'apiVersion: v1\nkind: Pod\nmetadata: {name: p, namespace: optest}\nspec:\n  containers: [{name: c, image: busybox, securityContext: {privileged: true}}]\n'
check "Pod Security refuses a privileged pod" "$(printf '%s' "$PRIV" | vm 1 "$A apply --dry-run=server -f - 2>&1" | grep -c 'violates PodSecurity')" 1
check "the policy refuses an admin node toleration" "$(printf '%s  tolerations: [{key: node-role.kubernetes.io/control-plane, operator: Exists}]\n' "$POD" \
  | vm 1 "$A apply --dry-run=server -f - 2>&1" | grep -c 'appliance-app-pods')" 1
check "the policy refuses nodeName" "$(printf '%s  nodeName: admin1\n' "$POD" \
  | vm 1 "$A apply --dry-run=server -f - 2>&1" | grep -c 'appliance-app-pods')" 1
check "a plain pod passes" "$(printf '%s' "$POD" | vm 1 "$A apply --dry-run=server -f - 2>&1" | grep -c 'created (server dry run)')" 1

echo "=== cluster-admin"
save admin $'apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\nmetadata: {name: op-admin}\nroleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: cluster-admin}\nsubjects: [{kind: ServiceAccount, name: default, namespace: optest}]\n' invalid
check "Kubernetes refused the binding" "$(message admin | grep -c forbidden)" 1
check "no binding in the cluster" "$(vm 1 "$K get clusterrolebinding op-admin -o name 2>/dev/null" | wc -l | tr -d ' ')" 0
check "a webhook is refused at save" "$(call PUT /api/apps/op/manifests/hook "$(body $'apiVersion: admissionregistration.k8s.io/v1\nkind: MutatingWebhookConfiguration\nmetadata: {name: op-hook}\n')")" 400

echo "=== persistent volumes"
save nfs $'apiVersion: v1\nkind: PersistentVolume\nmetadata: {name: op-nfs}\nspec:\n  capacity: {storage: 1Gi}\n  accessModes: [ReadWriteMany]\n  nfs: {server: 10.10.0.250, path: /x}\n' applied
check "the NFS volume is in the cluster" "$(vm 1 "$K get pv op-nfs -o jsonpath='{.spec.nfs.path}'")" /x
check "a hostPath volume is refused at save" "$(call PUT /api/apps/op/manifests/host "$(body $'apiVersion: v1\nkind: PersistentVolume\nmetadata: {name: op-host}\nspec:\n  hostPath: {path: /}\n')")" 400

echo "=== an operator"
save crd $'apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata: {name: widgets.example.com}\nspec:\n  group: example.com\n  scope: Namespaced\n  names: {plural: widgets, singular: widget, kind: Widget}\n  versions: [{name: v1, served: true, storage: true, schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}}]\n' applied
check "the applier holds the custom resources in every namespace" "$(can list widgets.example.com --all-namespaces)" yes
save role $'apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: op-widgets}\nrules:\n  - {apiGroups: [example.com], resources: [widgets], verbs: ["*"]}\n  - {apiGroups: [apps], resources: [deployments], verbs: [get, list, watch]}\n' applied
save pods $'apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: op-pods}\nrules: [{apiGroups: [""], resources: [pods], verbs: [create]}]\n' invalid
check "Kubernetes refused pod create in every namespace" "$(message pods | grep -c forbidden)" 1
save widget $'apiVersion: example.com/v1\nkind: Widget\nmetadata: {name: w}\n' applied
save served $'apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata: {name: things.metrics.k8s.io}\nspec:\n  group: metrics.k8s.io\n  scope: Namespaced\n  names: {plural: things, kind: Thing}\n  versions: [{name: v1, served: true, storage: true, schema: {openAPIV3Schema: {type: object}}}]\n' invalid
check "a CRD in a served group is refused" "$(message served | grep -c 'already serves')" 1

echo "=== delete"
check "delete the app with its objects" "$(call DELETE "/api/apps/op?objects=true")" 202
wait_until 180 "app op gone" "[ \"\$(sql \"select count(*) from apps where name = 'op'\")\" = 0 ]"
check "its ClusterRole is gone" "$(vm 1 "$K get clusterrole op-widgets -o name 2>/dev/null" | wc -l | tr -d ' ')" 0
check "its CRD is gone" "$(vm 1 "$K get crd widgets.example.com -o name 2>/dev/null" | wc -l | tr -d ' ')" 0
check "its volume is gone" "$(vm 1 "$K get pv op-nfs -o name 2>/dev/null" | wc -l | tr -d ' ')" 0
cleanup
echo "=== appliertest done"
