#!/usr/bin/env bash
# Load balancers step L4 (specs/workloads-lb-plan.md), on the Debian test cluster with one worker: the controller
# k8s-lb-controller. It publishes Services of type LoadBalancer on pool addresses, refuses what breaks a rule, hands a
# port on when the holder goes, and works on after the leader stops. Host routes come in step L5.
# The cluster needs the pool of lbpooltest.sh and a ready worker. SKIP_DEPLOY=1 skips the copy and the install run.
# Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }
get() { api -X "$1" -d "${3:-}" "$U$2"; }
body() { python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$1"; }
kc() { vm 1 "sudo k3s kubectl -n lbtest $*"; }
state() { sql "select state from manifests where app = '$1' and name = '$2'"; }
wait_state() { wait_until 180 "$1/$2 is $3" "[ \"\$(state $1 $2)\" = $3 ]"; }
svcip() { kc "get svc $1 -o jsonpath='{.status.loadBalancer.ingress[0].ip}'"; }
lbstate() { sql "select state || ' ' || coalesce(reason, '-') from lb_services where namespace = 'lbtest' and name = '$1'"; }
cfgsum() { vm 1 "sudo sha256sum /etc/haproxy/haproxy.cfg | cut -c1-16"; }
LOCKID=$((0x4C4243))  # the key of the advisory lock, "LBC"
POOLRE='^192\.168\.105\.24[1-6]$'

NS=$'apiVersion: v1\nkind: Namespace\nmetadata: {name: lbtest}\n'
WEB='apiVersion: apps/v1
kind: Deployment
metadata: {name: web, namespace: lbtest}
spec:
  replicas: 1
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      containers:
        - name: web
          image: busybox:1.36
          command: ["sh", "-c", "mkdir -p /www && echo hello-lb > /www/index.html && exec httpd -f -p 8080 -h /www"]
'
service() { # NAME PORT[,PORT...] [ANNOTATION LINE]: a Service of type LoadBalancer for the pods of web
  local ports="" p notes="  annotations: {}"
  for p in ${2//,/ }; do ports="$ports{name: p$p, port: $p, targetPort: 8080}, "; done
  [ -z "${3:-}" ] || notes="  annotations: {$3}"
  printf 'apiVersion: v1\nkind: Service\nmetadata:\n  name: %s\n  namespace: lbtest\n%s\nspec:\n  type: LoadBalancer\n  externalTrafficPolicy: Cluster\n  selector: {app: web}\n  ports: [%s]\n' \
    "$1" "$notes" "${ports%, }"
}
cleanup() {
  call DELETE "/api/apps/lbweb2?objects=true" >/dev/null; call DELETE "/api/apps/lbweb?objects=true" >/dev/null
  wait_until 120 "no operation is open" "[ \"\$(sql \"select count(*) from node_ops where kind in ('apply_manifest', 'delete_manifest', 'deploy_app', 'delete_app') and state in ('requested', 'running')\")\" = 0 ]" >/dev/null
  sql "delete from manifests where app in ('lbweb', 'lbweb2'); delete from apps where name in ('lbweb', 'lbweb2')" >/dev/null
  vm 1 "sudo k3s kubectl delete ns lbtest --ignore-not-found --wait=false" >/dev/null
  wait_until 180 "namespace lbtest gone" "! vm 1 'sudo k3s kubectl get ns lbtest -o name'" >/dev/null
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
check "a ready worker" "$(sql "select count(*) from worker_nodes where status = 'active' and k8s_ready")" 1
cleanup

echo "=== the controller"
for n in 1 2; do check "admin$n runs the controller" "$(vm $n 'systemctl is-active k8s-lb-controller')" active; done
wait_until 60 "one leader holds the lock" "[ \"\$(sql \"select count(*) from pg_locks where locktype = 'advisory' and objid = $LOCKID and granted\")\" = 1 ]"
BASE=$(cfgsum)

echo "=== a Service on one port"
check "the app" "$(call POST /api/apps '{"name": "lbweb", "pool": null}')" 201
for pair in "1-ns:$NS" "2-web:$WEB" "3-web:$(service web 9000)" "4-multi:$(service multi 15432,19187)"; do
  call PUT "/api/apps/lbweb/manifests/${pair%%:*}" "$(body "${pair#*:}")" >/dev/null
  wait_state lbweb "${pair%%:*}" applied
done
wait_until 180 "the pod is ready" "[ \"\$(kc \"get deploy web -o jsonpath='{.status.readyReplicas}'\")\" = 1 ]"
wait_until 90 "web gets an address" "svcip web | grep -qE '$POOLRE'"
IP=$(svcip web)
check "the Service carries the app label" "$(kc "get svc web -o jsonpath='{.metadata.labels.appliance/app}'")" lbweb
check "the status holds the port" "$(kc "get svc web -o jsonpath='{.status.loadBalancer.ingress[0].ports[0].port}'")" 9000
check "lb_services" "$(lbstate web)" "active -"
check "lb_listeners" "$(sql "select address || ':' || port from lb_listeners where namespace = 'lbtest' and name = 'web'")" "$IP:9000"
wait_until 120 "the page answers through the pool address" "[ \"\$(curl -s --max-time 5 http://$IP:9000/)\" = hello-lb ]"
check "an Event says it was published" "$(kc "get events --field-selector involvedObject.name=web,reason=Published -o name" | wc -l | tr -d ' ')" 1

echo "=== a Service on two ports"
wait_until 90 "multi gets an address" "svcip multi | grep -qE '$POOLRE'"
MIP=$(svcip multi)
for p in 15432 19187; do
  wait_until 120 "port $p answers" "[ \"\$(curl -s --max-time 5 http://$MIP:$p/)\" = hello-lb ]"
  for n in 1 2; do
    check "admin$n opens $MIP:$p on both sides" "$(vm $n "sudo iptables -S APPL-INPUT | grep -cE -- '-d $MIP/32 .*--dport $p -j ACCEPT'")" 2
  done
done

echo "=== the web ports"
check "ports 80 and 443" "$(call PUT /api/apps/lbweb/manifests/4b-edge "$(body "$(service edge 80,443)")")" 200
wait_state lbweb 4b-edge applied
wait_until 90 "edge gets an address" "svcip edge | grep -qE '$POOLRE'"
EIP=$(svcip edge)
check "edge is active" "$(lbstate edge)" "active -"
for p in 80 443; do
  wait_until 120 "port $p answers" "[ \"\$(curl -s --max-time 5 http://$EIP:$p/)\" = hello-lb ]"
  for n in 1 2; do
    check "admin$n opens $EIP:$p on both sides" "$(vm $n "sudo iptables -S APPL-INPUT | grep -cE -- '-d $EIP/32 .*--dport $p -j ACCEPT'")" 2
  done
done
check "a host name annotation changes nothing" "$(kc "annotate svc edge appliance.io/hostname=shop.test --overwrite" | grep -c annotated)" 1
sleep 5
check "edge stays active" "$(lbstate edge)" "active -"

echo "=== both admin nodes"
wait_until 120 "haproxy applied on both nodes" "[ \"\$(sql \"select count(distinct s.applied_hash) || ',' || count(*) from config_apply_status s join config_rendered r on r.app_name = s.app_name and r.app_version = s.app_version where s.app_name = 'haproxy' and s.status = 'ok' and s.applied_hash = r.hash\")\" = 1,2 ]"
wait_until 120 "iptables applied on both nodes" "[ \"\$(sql \"select count(*) from config_apply_status s join config_rendered r on r.app_name = s.app_name and r.app_version = s.app_version and r.scope = s.node_id where s.app_name = 'iptables' and s.status = 'ok' and s.applied_hash = r.hash\")\" = 2 ]"
check "the same config on both" "$(vm 1 'sudo sha256sum < /etc/haproxy/haproxy.cfg')" "$(vm 2 'sudo sha256sum < /etc/haproxy/haproxy.cfg')"

echo "=== refusals"
AFTER=$(cfgsum)
check "a Service on 6443" "$(call PUT /api/apps/lbweb/manifests/5-ssh "$(body "$(service ssh 6443)")")" 200
wait_state lbweb 5-ssh applied
wait_until 90 "ssh is refused" "[ \"\$(lbstate ssh)\" = 'refused PortReserved' ]"
check "no ingress on it" "$(svcip ssh)" ""
check "an Event gives the reason" "$(kc "get events --field-selector involvedObject.name=ssh,reason=PortReserved -o name" | wc -l | tr -d ' ')" 1
check "the haproxy file is unchanged" "$(cfgsum)" "$AFTER"
check "a second app" "$(call POST /api/apps '{"name": "lbweb2", "pool": null}')" 201
check "the same port on the same address" "$(call PUT /api/apps/lbweb2/manifests/1-dup "$(body "$(service dup 9000 "appliance.io/address: \"$IP\"")")")" 200
wait_state lbweb2 1-dup applied
wait_until 90 "dup is refused" "[ \"\$(lbstate dup)\" = 'refused PortInUse' ]"
check "no ingress on dup" "$(svcip dup)" ""

echo "=== a port is handed on"
check "delete the first Service" "$(kc 'delete svc web' | grep -c deleted)" 1
wait_until 90 "dup gets the address" "[ \"\$(svcip dup)\" = $IP ]"
check "dup is active" "$(lbstate dup)" "active -"
wait_until 120 "the page answers for dup" "[ \"\$(curl -s --max-time 5 http://$IP:9000/)\" = hello-lb ]"
check "web is out of lb_services" "$(sql "select count(*) from lb_services where namespace = 'lbtest' and name = 'web'")" 0

echo "=== the leader stops"
LEADER=$(sql "select substr(a.application_name, 15) from pg_locks l join pg_stat_activity a on a.pid = l.pid where l.locktype = 'advisory' and l.objid = $LOCKID and l.granted")
L=1; [ "$LEADER" = "$(vm 1 hostname)" ] || L=2
[ "$LEADER" = "$(vm $L hostname)" ] || { echo "FAIL the leader '$LEADER' is no admin node"; exit 1; }
echo "the leader is admin$L"
vm $L 'sudo systemctl stop k8s-lb-controller'
check "a new Service" "$(call PUT /api/apps/lbweb/manifests/6-after "$(body "$(service after 9100)")")" 200
wait_state lbweb 6-after applied
wait_until 90 "the other node publishes it" "svcip after | grep -qE '$POOLRE'"
check "the lock moved" "$(sql "select count(*) from pg_locks l join pg_stat_activity a on a.pid = l.pid where l.locktype = 'advisory' and l.objid = $LOCKID and l.granted and a.application_name <> 'lb-controller@$LEADER'")" 1
wait_until 120 "the new port answers" "[ \"\$(curl -s --max-time 5 http://$(svcip after):9100/)\" = hello-lb ]"
vm $L 'sudo systemctl start k8s-lb-controller'
wait_until 30 "the first leader runs again" "[ \"\$(vm $L 'systemctl is-active k8s-lb-controller')\" = active ]"

echo "=== delete"
cleanup
wait_until 90 "no service rows" "[ \"\$(sql 'select count(*) from lb_services')\" = 0 ]"
check "no listeners" "$(sql 'select count(*) from lb_listeners')" 0
check "haproxy data holds no listener" "$(sql "select jsonb_array_length(data -> 'lb' -> 'listeners') from config_data where app_name = 'haproxy'")" 0
check "iptables data holds no port" "$(sql "select string_agg(jsonb_array_length(data -> 'lb_tcp_ports')::text, ',') from config_data where app_name = 'iptables'")" 0,0
wait_until 120 "the old haproxy file is back" "[ \"\$(cfgsum)\" = $BASE ]"
check "no traceback in the logs" "$(for n in 1 2; do vm $n "sudo journalctl -u k8s-lb-controller --since '-30 min' --no-pager | grep -c Traceback"; done | tr '\n' ' ')" "0 0 "
echo "=== LBCTLTEST END"
