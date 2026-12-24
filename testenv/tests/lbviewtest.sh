#!/usr/bin/env bash
# Load balancers step L7 (specs/workloads-lb-plan.md): the read-only views. GET /api/load-balancers lists the Services
# with their state, reason, message and listeners, and the haproxy apply status of each admin node. The dashboard
# shows the address or the refusal in the row of the app, and the apps page shows the configuration. SKIP_DEPLOY=1 skips the copy and the install run.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" -d "${3:-}" "$U$2"; }
body() { python3 -c "import json,sys; print(json.dumps({'content': sys.argv[1]}))" "$1"; }
field() { api "$U/api/load-balancers" | python3 -c "import json,sys; d=json.load(sys.stdin); $1"; }
service() { # NAME PORT
  printf 'apiVersion: v1\nkind: Service\nmetadata: {name: %s, namespace: lbview}\nspec:\n  type: LoadBalancer\n  selector: {app: none}\n  ports: [{name: p%s, port: %s, targetPort: 8080}]\n' "$1" "$2" "$2"
}
cleanup() {
  call DELETE "/api/apps/lbview?objects=true" >/dev/null
  wait_until 120 "no operation is open" "[ \"\$(sql \"select count(*) from node_ops where state in ('requested', 'running') and target like '%lbview%'\")\" = 0 ]" >/dev/null
  sql "delete from manifests where app = 'lbview'; delete from apps where name = 'lbview'" >/dev/null
  vm 1 "sudo k3s kubectl delete ns lbview --ignore-not-found --wait=false" >/dev/null
}

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
check "login" "$(login)" 200
check "no session, no data" "$(curl -sk -o /dev/null -w '%{http_code}' $U/api/load-balancers)" 401
cleanup

echo "=== two Services"
check "the app" "$(call POST /api/apps '{"name": "lbview", "pool": null}')" 201
call PUT /api/apps/lbview/manifests/1-ns "$(body $'apiVersion: v1\nkind: Namespace\nmetadata: {name: lbview}\n')" >/dev/null
wait_until 120 "namespace applied" "[ \"\$(sql \"select state from manifests where app = 'lbview' and name = '1-ns'\")\" = applied ]"
call PUT /api/apps/lbview/manifests/2-good "$(body "$(service good 9100)")" >/dev/null
wait_until 120 "good applied" "[ \"\$(sql \"select state from manifests where app = 'lbview' and name = '2-good'\")\" = applied ]"
call PUT /api/apps/lbview/manifests/3-bad "$(body "$(service bad 6443)")" >/dev/null
wait_until 120 "bad applied" "[ \"\$(sql \"select state from manifests where app = 'lbview' and name = '3-bad'\")\" = applied ]"
wait_until 90 "the controller has seen both" "[ \"\$(sql \"select count(*) from lb_services where namespace = 'lbview'\")\" = 2 ]"

echo "=== the API"
check "good is active" "$(field "print([s['state'] for s in d['services'] if s['name'] == 'good'][0])")" active
check "good has the app and an address" "$(field "s = [s for s in d['services'] if s['name'] == 'good'][0]; print(s['app'], s['address'] is not None)")" "lbview True"
check "good has one listener on 9100" "$(field "s = [s for s in d['services'] if s['name'] == 'good'][0]; print([l['port'] for l in s['listeners']])")" "[9100]"
check "bad is refused with a reason" "$(field "s = [s for s in d['services'] if s['name'] == 'bad'][0]; print(s['state'], s['reason'], len(s['listeners']))")" "refused PortReserved 0"
check "the message names the port" "$(field "s = [s for s in d['services'] if s['name'] == 'bad'][0]; print('6443' in s['message'])")" True
check "both admin nodes report haproxy" "$(field "print([h['node'] for h in d['haproxy']])")" "['admin1', 'admin2']"
check "haproxy is ok" "$(field "print(sorted({h['status'] for h in d['haproxy']}))")" "['ok']"

echo "=== the pages"
check "the dashboard lists the apps" "$(api $U/ui/ | grep -c 'id="apps"')" 1
check "the dashboard script reads the API" "$(api $U/ui/dashboard.js | grep -c 'api/load-balancers')" 1
check "the apps page script reads the API" "$(api $U/ui/apps.js | grep -c 'api/load-balancers')" 1
check "the admin page does not" "$(api $U/ui/admin.js | grep -c 'api/load-balancers')" 0

echo "=== delete"
cleanup
wait_until 90 "no service rows" "[ \"\$(sql \"select count(*) from lb_services where namespace = 'lbview'\")\" = 0 ]"
echo "=== LBVIEWTEST END"
