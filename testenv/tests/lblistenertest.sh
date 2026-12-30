#!/usr/bin/env bash
# Load balancers step L5 (specs/workloads-lb-plan.md), on the Debian test cluster with one worker: a pod on a worker
# reaches a pool address (the internal accept rule), and a listener that haproxy could not bind (a port that another
# process holds) shows in the apply status, in lb_services and as an Event, and clears when the port is free.
# SKIP_DEPLOY=1 skips the copy and the install run. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }
body() { python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$1"; }
kc() { vm 1 "sudo k3s kubectl -n lbtest $*"; }
state() { sql "select state from manifests where app = '$1' and name = '$2'"; }
wait_state() { wait_until 180 "$1/$2 is $3" "[ \"\$(state $1 $2)\" = $3 ]"; }
svcip() { kc "get svc $1 -o jsonpath='{.status.loadBalancer.ingress[0].ip}'"; }
lbstate() { sql "select state || ' ' || coalesce(reason, '-') from lb_services where namespace = 'lbtest' and name = '$1'"; }
POOLRE='^192\.168\.105\.24[1-6]$'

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
service() { # NAME PORT
  printf 'apiVersion: v1\nkind: Service\nmetadata: {name: %s, namespace: lbtest}\nspec:\n  type: LoadBalancer\n  externalTrafficPolicy: Cluster\n  selector: {app: web}\n  ports: [{name: p%s, port: %s, targetPort: 8080}]\n' "$1" "$2" "$2"
}
# pod_gets URL: a pod on a worker fetches URL, the output is the page.
pod_gets() {
  kc "delete pod probe --ignore-not-found --wait=true" >/dev/null
  kc "run probe --image=busybox:1.36 --restart=Never --command -- wget -qO- -T 5 $1" >/dev/null
  wait_until 90 "the probe pod ended" "kc 'get pod probe -o jsonpath={.status.phase}' | grep -qE 'Succeeded|Failed'" >/dev/null
  kc "logs probe" 2>/dev/null
}
cleanup() {
  vm 2 "sudo systemctl stop lbbusy 2>/dev/null; sudo systemctl reset-failed lbbusy 2>/dev/null; true" >/dev/null
  call DELETE "/api/apps/lbweb?objects=true" >/dev/null
  wait_until 120 "no operation is open" "[ \"\$(sql \"select count(*) from node_ops where kind in ('apply_manifest', 'delete_manifest', 'deploy_app', 'delete_app') and state in ('requested', 'running')\")\" = 0 ]" >/dev/null
  sql "delete from manifests where app = 'lbweb'; delete from apps where name = 'lbweb'; delete from namespaces where name = 'lbtest'" >/dev/null
  vm 1 "sudo k3s kubectl delete ns lbtest --ignore-not-found --wait=false" >/dev/null
  wait_until 180 "namespace lbtest gone" "! vm 1 'sudo k3s kubectl get ns lbtest -o name'" >/dev/null
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
check "a ready worker" "$(sql "select count(*) from worker_nodes where status = 'active' and k8s_ready")" 1
for n in 1 2; do
  check "the reconciler account may read the sockets on admin$n" "$(vm $n 'sudo -u k8s-reconciler sudo -n /usr/bin/ss -Hltnp 2>&1 | grep -c LISTEN | grep -qv "^0$" && echo yes')" yes
  check "only that form of ss" "$(vm $n 'sudo -u k8s-reconciler sudo -n /usr/bin/ss -a 2>&1 | grep -c "password is required\|not allowed"')" 1
done
cleanup

echo "=== a pod reaches a pool address"
check "the namespace" "$(call POST /api/namespaces '{"name": "lbtest"}')" 201
check "the app" "$(call POST /api/apps '{"name": "lbweb", "namespace": "lbtest", "pool": null}')" 201
for pair in "2-web:$WEB" "3-web:$(service web 9000)"; do
  call PUT "/api/apps/lbweb/manifests/${pair%%:*}" "$(body "${pair#*:}")" >/dev/null
  wait_state lbweb "${pair%%:*}" applied
done
wait_until 180 "the pod is ready" "[ \"\$(kc \"get deploy web -o jsonpath='{.status.readyReplicas}'\")\" = 1 ]"
wait_until 90 "web gets an address" "svcip web | grep -qE '$POOLRE'"
IP=$(svcip web)
wait_until 120 "the host reaches it" "[ \"\$(curl -s --max-time 5 http://$IP:9000/)\" = hello-lb ]"
check "the internal rule is on both nodes" "$(for n in 1 2; do vm $n "sudo iptables -S APPL-INPUT | grep -cE -- '-s 10.10.0.0/24 -d $IP/32 .*--dport 9000 -j ACCEPT'"; done | tr '\n' ' ')" "1 1 "
check "a pod reaches it" "$(pod_gets http://$IP:9000/)" hello-lb
M=1; [ "$(vm 1 "ip -o -4 addr show | grep -c '$IP/'")" = 1 ] || M=2
echo "the pool address is on admin$M"
vm $M 'sudo systemctl stop keepalived'
wait_until 60 "the other node holds the address" "[ \"\$(vm $((3 - M)) \"ip -o -4 addr show | grep -c '$IP/'\")\" = 1 ]"
check "a pod reaches it from the other node" "$(pod_gets http://$IP:9000/)" hello-lb
vm $M 'sudo systemctl start keepalived'
wait_until 60 "keepalived runs again" "[ \"\$(vm $M 'systemctl is-active keepalived')\" = active ]"

echo "=== a port that another process holds"
vm 2 'sudo systemd-run --quiet --unit lbbusy python3 -m http.server 9500 --bind 0.0.0.0 --directory /tmp'
wait_until 20 "admin2 holds port 9500" "[ \"\$(vm 2 \"sudo ss -ltn | grep -c ':9500 '\")\" = 1 ]"
call PUT /api/apps/lbweb/manifests/4-busy "$(body "$(service busy 9500)")" >/dev/null
wait_state lbweb 4-busy applied
wait_until 90 "busy gets an address" "svcip busy | grep -qE '$POOLRE'"
BIP=$(svcip busy)
wait_until 180 "admin2 reports the listener" "[ \"\$(sql \"select count(*) from config_apply_status where app_name = 'haproxy' and node_id = 'admin2' and status = 'error' and error_message like '%does not listen on%$BIP:9500%'\")\" = 1 ]"
check "admin1 has applied the config" "$(sql "select status from config_apply_status where app_name = 'haproxy' and node_id = 'admin1'")" ok
check "admin1 listens on it" "$(vm 1 "sudo ss -ltnp | grep -c '$BIP:9500.*haproxy'")" 1
# The reconciler tries the new file again on each pass and puts the old one back, so the new file shows for a
# moment during a pass.
wait_until 30 "admin2 keeps the old file" "[ \"\$(vm 2 \"sudo grep -c '$BIP:9500' /etc/haproxy/haproxy.cfg\")\" = 0 ]"
wait_until 90 "the Service carries the reason" "[ \"\$(lbstate busy)\" = 'active ListenerMissing' ]"
check "the message names the node and port" "$(sql "select message like '%admin2%$BIP:9500%' from lb_services where name = 'busy'")" t
wait_until 60 "an Event gives the reason" "[ \"\$(kc 'get events --field-selector involvedObject.name=busy,reason=ListenerMissing -o name' | wc -l | tr -d ' ')\" = 1 ]"
check "the Service stays published" "$(svcip busy)" "$BIP"
check "web still answers" "$(curl -s --max-time 5 http://$IP:9000/)" hello-lb

echo "=== the port is free again"
vm 2 'sudo systemctl stop lbbusy; sudo systemctl reset-failed lbbusy 2>/dev/null; true'
# The reconciler tries again on its next pass (every 300 seconds). A restart makes that pass now.
vm 2 'sudo systemctl restart haproxy-reconciler'
wait_until 120 "admin2 applies the config" "[ \"\$(sql \"select status from config_apply_status where app_name = 'haproxy' and node_id = 'admin2'\")\" = ok ]"
check "admin2 listens on it" "$(vm 2 "sudo ss -ltnp | grep -c '$BIP:9500.*haproxy'")" 1
wait_until 90 "the reason is gone" "[ \"\$(lbstate busy)\" = 'active -' ]"
wait_until 120 "the page answers on the port" "[ \"\$(curl -s --max-time 5 http://$BIP:9500/)\" = hello-lb ]"

echo "=== delete"
cleanup
wait_until 90 "no service rows" "[ \"\$(sql 'select count(*) from lb_services')\" = 0 ]"
check "no traceback in the logs" "$(for n in 1 2; do vm $n "sudo journalctl -u k8s-lb-controller -u haproxy-reconciler --since '-30 min' --no-pager | grep -c Traceback"; done | tr '\n' ' ')" "0 0 "
echo "=== LBLISTENERTEST END"
