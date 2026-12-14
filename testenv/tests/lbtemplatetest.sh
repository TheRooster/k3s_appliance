#!/usr/bin/env bash
# Load balancers step L3 (specs/workloads-lb-plan.md), on the Debian test cluster: the lb sections of haproxy.j2 and
# iptables.j2. With no lb data both files stay byte for byte as they were. With data, haproxy listens on the pool
# address and the firewall opens that address and port. SKIP_DEPLOY=1 skips the copy and the install run.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
ADDR=192.168.105.241
PORT=15432
CFG=/etc/haproxy/haproxy.cfg
RULES=/etc/k8s-appliance/iptables.rules
sum() { vm "$1" "sudo sha256sum $2 | cut -c1-16"; }
# applied APP: both nodes applied the newest hash of APP.
applied() { sql "select count(*) from config_apply_status s join config_rendered r on r.app_name = s.app_name and r.app_version = s.app_version and r.scope in (s.node_id, 'global') where s.app_name = '$1' and s.status = 'ok' and s.applied_hash = r.hash"; }

# The files of an earlier test may still be changing (a reconciler applies its data within seconds). Take the base
# when the live file of each node equals the stored render.
rendered() { sql "select left(hash, 16) from config_rendered where app_name = '$1' and scope = '$2'" | head -1; }
settled() { [ "$(sum 1 $CFG)" = "$(rendered haproxy global)" ] && [ "$(sum 2 $CFG)" = "$(rendered haproxy global)" ] \
  && [ "$(sum 1 $RULES)" = "$(rendered iptables admin1)" ] && [ "$(sum 2 $RULES)" = "$(rendered iptables admin2)" ]; }
[ -n "${BASE_FILES:-}" ] || wait_until 180 "the files match their renders" settled
# BASE_FILES: the 4 hashes of an earlier run, for a rerun that starts with lb data in place.
BASE="${BASE_FILES:-$(sum 1 $CFG) $(sum 2 $CFG) $(sum 1 $RULES) $(sum 2 $RULES)}"
echo "files before: $BASE"
if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
copy_repo 1; d=$(rerun 1); echo "admin1 deploy: $d"; [ -n "$d" ] || { echo "FAIL admin1 deploy"; exit 1; }
copy_repo 2; d=$(rerun 2); echo "admin2 deploy: $d"; [ -n "$d" ] || { echo "FAIL admin2 deploy"; exit 1; }
check "admin1 re-run" "$(rerun 1)" changed=0
fi
echo "=== no lb data: the files stay as they were"
wait_until 120 "both templates are seeded" "[ \$(sql \"select count(*) from config_templates where template like '%lb_tcp_ports%' or template like '%lb.listeners%'\") -ge 2 ]"
wait_until 120 "haproxy applied" "[ \$(applied haproxy) -ge 2 ]"
wait_until 120 "iptables applied" "[ \$(applied iptables) -ge 2 ]"
check "files after the new templates" "$(sum 1 $CFG) $(sum 2 $CFG) $(sum 1 $RULES) $(sum 2 $RULES)" "$BASE"

echo "=== a listener on a pool address"
cat > /tmp/lbset.py <<'PY'
import json, sys
import psycopg2
from appliance_common.pipeline import update_config_data
app, scope, key = sys.argv[1:4]
value = json.loads(sys.stdin.read())
conn = psycopg2.connect("host=10.10.0.1 user=lb_ctl dbname=kea")
print(update_config_data(conn, app, scope, lambda d: dict(d, **{key: value})))
PY
vm 1 "cat > /tmp/lbset.py" < /tmp/lbset.py; rm -f /tmp/lbset.py
setdata() { # APP SCOPE KEY JSON
  printf '%s' "$4" | vm 1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/lb_ctl_db_password) PYTHONPATH=/opt/k8s-appliance/lib python3 /tmp/lbset.py $1 $2 $3' 2>&1 | tail -1"; }
LB='{"listeners": [{"id": "test_pg_15432", "address": "'$ADDR'", "port": '$PORT', "check_port": null, "proxy_protocol": false, "servers": [{"name": "pg", "addr": "10.10.0.1", "port": 5432}]}]}'
PORTS='[{"address": "'$ADDR'", "port": '$PORT'}]'
check "haproxy data written" "$(setdata haproxy global lb "$LB")" True
for n in 1 2; do check "iptables data of admin$n written" "$(setdata iptables admin$n lb_tcp_ports "$PORTS")" True; done
for n in 1 2; do
  wait_until 120 "admin$n listens on the pool address" "[ \"\$(vm $n \"sudo ss -ltn | grep -c '$ADDR:$PORT'\")\" = 1 ]"
  check "admin$n config has the frontend" "$(vm $n "sudo grep -c 'bind $ADDR:$PORT' $CFG")" 1
  check "admin$n opened the address and port, on both sides" "$(vm $n "sudo iptables -S APPL-INPUT | grep -cE -- '-d $ADDR/32 .*--dport $PORT -j ACCEPT'")" 2
done
# An SSLRequest of the Postgres protocol: the server answers one byte, S or N. The byte proves haproxy reached it.
check "Postgres answers through the pool address" "$(printf '\000\000\000\010\004\322\026\057' | nc -w 3 $ADDR $PORT 2>/dev/null | head -c1 | grep -c '[SN]')" 1
check "the next port of the address stays closed" "$(nc -z -w 2 $ADDR $((PORT + 1)) >/dev/null 2>&1 && echo yes || echo no)" no

echo "=== no lb data again: back to the old files"
check "haproxy data cleared" "$(setdata haproxy global lb '{"listeners": []}')" True
for n in 1 2; do check "iptables data of admin$n cleared" "$(setdata iptables admin$n lb_tcp_ports '[]')" True; done
wait_until 120 "the old haproxy file is back" "[ \"\$(sum 1 $CFG) \$(sum 2 $CFG)\" = \"$(echo $BASE | cut -d' ' -f1,2)\" ]"
wait_until 120 "the old rules file is back" "[ \"\$(sum 1 $RULES) \$(sum 2 $RULES)\" = \"$(echo $BASE | cut -d' ' -f3,4)\" ]"
wait_until 60 "the port is closed" "[ \"\$(vm 1 \"sudo ss -ltn | grep -c ':$PORT'\")\" = 0 ]"
vm 1 "sudo rm -f /tmp/lbset.py"
echo "=== LBTEMPLATETEST END"
