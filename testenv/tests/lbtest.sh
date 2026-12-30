#!/usr/bin/env bash
# Load balancers, the whole feature (specs/workloads-lb-plan.md step L8; test plan in specs/ccm-research.md section 7,
# without host routes and TLS). It runs the step tests in order, then two checks that only make sense on the whole:
#   1. before the controller, a LoadBalancer Service is pending and has a NodePort
#  10. a worker that leaves drops out of the haproxy backends, the status stays, and it comes back with the worker
# Needs the Debian test cluster with LB_POOL=192.168.105.240/29 installed and one worker. Stops at the first failure.
set -u -o pipefail
cd "$(dirname "$0")/../.." || exit 1
. testenv/tests/lib.sh
sql() { su_sql 1 "$1"; }
here=testenv/tests
step() { echo "=== $1"; shift; "$@" || { echo "FAIL $1"; exit 1; }; }
kc() { vm 1 "sudo k3s kubectl $*"; }

# A run that stopped early leaves its apps (lbweb and lbweb2 of the step tests, lbgone of step 10), and their
# Services would fail the step tests.
login >/dev/null
for app in lbgone lbweb2 lbweb; do api -o /dev/null -X DELETE "$U/api/apps/$app?objects=true"; done
wait_until 300 "no app of an earlier run" "[ \"\$(sql \"select count(*) from apps where name in ('lbgone', 'lbweb', 'lbweb2')\")\" = 0 ]"
sql "delete from namespaces where name in ('lbfull', 'lbgone', 'lbtest', 'lbview')" >/dev/null
vm 1 "sudo k3s kubectl delete ns lbfull lbtest lbgone --ignore-not-found --wait=false" >/dev/null
wait_until 180 "no lb_services row of an earlier run" "[ \"\$(sql 'select count(*) from lb_services')\" = 0 ]"
if [ -z "${ONLY_STEP10:-}" ]; then  # ONLY_STEP10=1 reruns the last 2 checks after a failure there
step "database guard" env SKIP_DEPLOY=${SKIP_DEPLOY:-} bash $here/lbdbtest.sh
step "templates" env SKIP_DEPLOY=1 bash $here/lbtemplatetest.sh

echo "=== 1. pending without the controller"
login >/dev/null
body() { python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$1"; }
put() { api -o /dev/null -X PUT -d "$(body "$3")" "$U/api/apps/$1/manifests/$2"; }
applied() { wait_until 120 "$1 applied" "[ \"\$(sql \"select state from manifests where app = '$2' and name = '$3'\")\" = applied ]"; }
for n in 1 2; do vm $n "sudo systemctl stop k8s-lb-controller"; done
check "the namespace" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{"name": "lbfull"}' $U/api/namespaces)" 201
check "the app" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{"name": "lbfull", "namespace": "lbfull", "pool": null}' $U/api/apps)" 201
put lbfull 2-svc $'apiVersion: v1\nkind: Service\nmetadata: {name: early, namespace: lbfull}\nspec:\n  type: LoadBalancer\n  selector: {app: none}\n  ports: [{name: p9300, port: 9300, targetPort: 8080}]\n'; applied service lbfull 2-svc
check "no ingress without the controller" "$(kc "-n lbfull get svc early -o jsonpath='{.status.loadBalancer.ingress}'")" ""
check "the Service has a NodePort" "$(kc "-n lbfull get svc early -o jsonpath='{.spec.ports[0].nodePort}'" | grep -cE '^3[0-9]{4}$')" 1
for n in 1 2; do vm $n "sudo systemctl start k8s-lb-controller"; done
wait_until 90 "the controller gives it an address" "kc \"-n lbfull get svc early -o jsonpath='{.status.loadBalancer.ingress[0].ip}'\" | grep -qE '^192\\.168\\.105\\.24[1-6]\$'"
api -o /dev/null -X DELETE "$U/api/apps/lbfull?objects=true"
wait_until 120 "the first app is gone" "[ \"\$(sql \"select count(*) from apps where name = 'lbfull'\")\" = 0 ]"
api -o /dev/null -X DELETE "$U/api/namespaces/lbfull"
wait_until 300 "its namespace is gone" "[ \"\$(sql \"select count(*) from namespaces where name = 'lbfull'\")\" = 0 ]"

step "controller" env SKIP_DEPLOY=1 bash $here/lbctltest.sh
step "listener check and pods" env SKIP_DEPLOY=1 bash $here/lblistenertest.sh
step "views" env SKIP_DEPLOY=1 bash $here/lbviewtest.sh

fi

echo "=== 10. a worker leaves and comes back"
login >/dev/null
api -o /dev/null -X DELETE "$U/api/apps/lbgone?objects=true"
wait_until 180 "no app of an earlier run" "[ \"\$(sql \"select count(*) from apps where name = 'lbgone'\")\" = 0 ]"
MAC=52:54:00:00:03:01
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
ID=$(row node_id)
[ -n "$ID" ] || { echo "FAIL no worker row for $MAC"; exit 1; }
# The address of the running node. hw_facts holds the address of the discovery boot, which can differ.
WIP=$(vm 1 "sudo k3s kubectl get nodes -l appliance/node-id=$ID -o jsonpath='{.items[0].status.addresses[?(@.type==\"InternalIP\")].address}'")
api -o /dev/null -X POST -d '{"name": "lbgone"}' $U/api/namespaces
check "the app" "$(api -o /dev/null -w '%{http_code}' -X POST -d '{"name": "lbgone", "namespace": "lbgone", "pool": null}' $U/api/apps)" 201
SVC=$'apiVersion: v1\nkind: Service\nmetadata: {name: gone, namespace: lbgone}\nspec:\n  type: LoadBalancer\n  selector: {app: none}\n  ports: [{name: p9400, port: 9400, targetPort: 8080}]\n'
api -o /dev/null -X PUT -d "$(python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$SVC")" $U/api/apps/lbgone/manifests/1-all
wait_until 120 "applied" "[ \"\$(sql \"select state from manifests where app = 'lbgone'\")\" = applied ]"
wait_until 90 "listener row" "[ \"\$(sql \"select count(*) from lb_listeners where port = 9400\")\" = 1 ]"
NP=$(sql "select node_port from lb_listeners where port = 9400")
servers() { vm 1 "sudo grep -cE 'server .*:$NP( |\$)' /etc/haproxy/haproxy.cfg" || true; }
wait_until 90 "the worker is a backend" "[ \"\$(servers)\" = 1 ]"
check "the backend is the worker" "$(vm 1 "sudo grep -cE 'server .*$WIP:$NP( |\$)' /etc/haproxy/haproxy.cfg")" 1

op=$(api -X POST $U/api/nodes/$ID/deprovision | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])')
wait_until 900 "removal finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
check "removal done" "$(sql "select state from node_ops where op_id = $op")" "done"
wait_until 90 "no backend is left" "[ \"\$(servers)\" = 0 ]"
check "the status stays" "$(sql "select state from lb_services where name = 'gone'")" active
check "the address stays" "$(sql "select (address is not null)::text from lb_services where name = 'gone'")" true
for n in 1 2; do check "admin$n has the listener with no server" "$(vm $n "sudo ss -ltn | grep -c ':9400 '")" 1; done

$T worker
wait_until 1500 "the worker is known again" "[ -n \"\$(row node_id)\" ]"
ID=$(row node_id)
if [ "$(row 'pre_config is not null')" != t ]; then
  wait_until 900 "the worker reports its address" "[ -n \"\$(row \"hw_facts ->> 'ip'\")\" ]"
  check "pre-config" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"mounts": []}' $U/api/nodes/$ID/pre-config)" 200
  check "reboot to the leased address" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
fi
wait_until 1800 "the worker is active and Ready" "[ \"\$(row \"status || ' ' || coalesce(k8s_ready::text, '')\")\" = 'active true' ]"
wait_until 120 "the server is back" "[ \"\$(servers)\" = 1 ]"

echo "=== 11. delete"
api -o /dev/null -X DELETE "$U/api/apps/lbgone?objects=true"
wait_until 180 "rows gone" "[ \"\$(sql \"select count(*) from lb_services\")\" = 0 ]"
wait_until 180 "the app is gone" "[ \"\$(sql \"select count(*) from apps where name = 'lbgone'\")\" = 0 ]"
check "delete its namespace" "$(api -o /dev/null -w '%{http_code}' -X DELETE "$U/api/namespaces/lbgone")" 202
wait_until 300 "its namespace is gone" "[ \"\$(sql \"select count(*) from namespaces where name = 'lbgone'\")\" = 0 ]"
for n in 1 2; do
  check "admin$n has no listener of the test" "$(vm $n "sudo ss -ltn | grep -c ':9400 '")" 0
  check "admin$n has no rule of the test" "$(vm $n "sudo iptables -S APPL-INPUT | grep -c -- '--dport 9400 '")" 0
done
check "no lb data in haproxy" "$(sql "select (data ? 'lb' and jsonb_array_length(data -> 'lb' -> 'listeners') > 0)::text from config_data where app_name = 'haproxy'")" false
echo "ALL PASS"
