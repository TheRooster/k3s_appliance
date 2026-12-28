#!/usr/bin/env bash
# Load balancers step L2 (specs/workloads-lb-plan.md), on the Debian test cluster: migration 0018, the database role
# lb_ctl and the trigger that keeps it to 2 keys of config_data, and the seed that keeps those keys.
# SKIP_DEPLOY=1 skips the deploy. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
PW='$(sudo cat /etc/k8s-appliance/secrets/lb_ctl_db_password)'
# SQL as lb_ctl: prints the result, or the error text on one line.
lb() { printf '%s\n' "$1" | vm 1 "PGPASSWORD=$PW psql -w -tA -h 10.10.0.1 -U lb_ctl -d kea -v ON_ERROR_STOP=1 2>&1 | tr '\n' ' '"; }
denied() { lb "$2" | grep -c "$3"; }
LB='{"listeners": []}'

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
copy_repo 1; d=$(rerun 1); echo "admin1 deploy: $d"; [ -n "$d" ] || { echo "FAIL admin1 deploy"; exit 1; }
# A new secret is made on the node that runs the installer first. The other node gets a copy before its run,
# or it would make its own and reset the database password.
vm 1 "sudo cat /etc/k8s-appliance/secrets/lb_ctl_db_password" | vm 2 "sudo tee /etc/k8s-appliance/secrets/lb_ctl_db_password >/dev/null && sudo chmod 600 /etc/k8s-appliance/secrets/lb_ctl_db_password"
copy_repo 2; d=$(rerun 2); echo "admin2 deploy: $d"; [ -n "$d" ] || { echo "FAIL admin2 deploy"; exit 1; }
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "migration head" "$(sql 'select version_num from alembic_version')" "$MIG_HEAD"
check "tables" "$(sql "select string_agg(table_name, ',' order by table_name) from information_schema.tables where table_name like 'lb\_%'")" lb_listeners,lb_services
check "one secret on both nodes" "$(vm 1 'sudo md5sum < /etc/k8s-appliance/secrets/lb_ctl_db_password')" "$(vm 2 'sudo md5sum < /etc/k8s-appliance/secrets/lb_ctl_db_password')"
check "lb_ctl logs in" "$(lb 'select current_user')" "lb_ctl "
sql "update config_data set data = data - 'lb' where app_name = 'haproxy'" >/dev/null
sql "update config_data set data = data - 'lb_tcp_ports' where app_name = 'iptables'" >/dev/null

echo "=== what lb_ctl may write"
check "haproxy lb key" "$(lb "update config_data set data = data || '{\"lb\": $LB}' where app_name = 'haproxy' and scope = 'global'")" "UPDATE 1 "
check "the key is stored" "$(sql "select data -> 'lb' from config_data where app_name = 'haproxy'")" '{"listeners": []}'
check "iptables lb_tcp_ports" "$(lb "update config_data set data = data || '{\"lb_tcp_ports\": [{\"address\": \"192.168.105.242\", \"port\": 9000}, {\"address\": \"192.168.105.242\", \"port\": 80}]}' where app_name = 'iptables' and scope = 'admin1'")" "UPDATE 1 "
check "an empty list" "$(lb "update config_data set data = data || '{\"lb_tcp_ports\": []}' where app_name = 'iptables' and scope = 'admin1'")" "UPDATE 1 "

echo "=== what lb_ctl may not write"
check "another key of haproxy" "$(denied 1 "update config_data set data = data || '{\"bind_port\": 9}' where app_name = 'haproxy'" 'only the key lb of the haproxy')" 1
check "another key of iptables" "$(denied 1 "update config_data set data = data || '{\"external_tcp_ports\": []}' where app_name = 'iptables' and scope = 'admin1'" 'only the key lb_tcp_ports')" 1
check "removing a key of haproxy" "$(denied 1 "update config_data set data = data - 'maxconn' where app_name = 'haproxy'" 'only the key lb of the haproxy')" 1
check "the keepalived row" "$(denied 1 "update config_data set data = data || '{\"lb\": 1}' where app_name = 'keepalived'" 'only the haproxy and iptables')" 1
check "the nginx row" "$(denied 1 "update config_data set data = data || '{\"lb\": 1}' where app_name = 'nginx'" 'only the haproxy and iptables')" 1
check "moving a row" "$(denied 1 "update config_data set scope = 'zz' where app_name = 'haproxy'" 'does not move rows')" 1
check "a new row" "$(denied 1 "insert into config_data (app_name, scope, data) values ('haproxy', 'zz', '{}')" 'does not create rows')" 1
check "a delete" "$(denied 1 "delete from config_data where app_name = 'haproxy'" 'permission denied')" 1
ADDR=192.168.105.242
ADMIN_VIP=$(sql "select data ->> 'external_vip' from config_data where app_name = 'iptables' and scope = 'admin1'")
setp() { lb "update config_data set data = data || '{\"lb_tcp_ports\": [{\"address\": \"$1\", \"port\": $2}]}' where app_name = 'iptables' and scope = 'admin1'" | grep -c 'UPDATE 1'; }
# Refused: the ports that bind every address, the ports of the admin VIP on the admin VIP, and the range.
for port in 22 6443 6444 10250 1023 30000 99999; do check "port $port on a pool address" "$(setp $ADDR $port)" 0; done
for port in 8080 8443; do check "port $port on the admin VIP" "$(setp "$ADMIN_VIP" $port)" 0; done
# Free: the admin ports on a pool address, and the ports of internal services, which bind internal addresses.
for port in 8080 8443 5432 2379 8008; do check "port $port on a pool address" "$(setp $ADDR $port)" 1; done
check "the last accepted entry is stored" "$(sql "select data -> 'lb_tcp_ports' from config_data where app_name = 'iptables' and scope = 'admin1'")" "[{\"port\": 8008, \"address\": \"$ADDR\"}]"
for bad in '"x"' '{"address": "192.168.105.242"}' '{"address": "192.168.105.242", "port": 9000, "extra": 1}' '{"address": "fd00::1", "port": 9000}' '{"address": "10.0.0.0/24", "port": 9000}' '{"address": "nope", "port": 9000}' '{"address": "192.168.105.242", "port": "9000x"}'; do
  check "bad entry $bad" "$(lb "update config_data set data = data || '{\"lb_tcp_ports\": [$bad]}' where app_name = 'iptables' and scope = 'admin1'" | grep -c 'UPDATE 1')" 0
done
check "a string for the list" "$(lb "update config_data set data = data || '{\"lb_tcp_ports\": \"x\"}' where app_name = 'iptables' and scope = 'admin1'" | grep -c 'UPDATE 1')" 0
check "the other roles keep their rule" "$(sql "select count(*) from pg_trigger where tgname = 'config_data_guard'")" 1

echo "=== the write path of the pipeline"
cat > /tmp/lbpipe.py <<'PY'
import os, psycopg2
from appliance_common.pipeline import update_config_data
conn = psycopg2.connect("host=10.10.0.1 user=lb_ctl dbname=kea")
print(update_config_data(conn, "haproxy", "global", lambda d: dict(d, lb={"listeners": [], "n": 1})))
PY
vm 1 "cat > /tmp/lbpipe.py" < /tmp/lbpipe.py
pipe() { vm 1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/lb_ctl_db_password) PYTHONPATH=/opt/k8s-appliance/lib python3 /tmp/lbpipe.py' 2>&1 | tail -1"; }
check "update_config_data as lb_ctl" "$(pipe)" True
check "the data is stored" "$(sql "select data -> 'lb' ->> 'n' from config_data where app_name = 'haproxy'")" 1
# Since step L3 the template renders the lb listeners, and an empty list renders no section. The stored render is the
# one that the template gives for the data (the first data change after an upgrade renders with the new template), and
# admin1 writes that render to its file.
wait_until 90 "admin1 writes the rendered file" "[ \"\$(vm 1 \"sudo sha256sum /etc/haproxy/haproxy.cfg\" | cut -c1-64)\" = \"\$(sql \"select hash from config_rendered where app_name = 'haproxy' and scope = 'global'\" | head -1)\" ]"
check "an empty listener list renders no lb frontend" "$(vm 1 "sudo grep -c 'frontend lb_' /etc/haproxy/haproxy.cfg || true")" 0
wait_until 90 "both nodes applied it" "[ \"\$(su_sql 1 \"select count(*) from config_apply_status s join config_rendered r on r.app_name = s.app_name where s.app_name = 'haproxy' and s.status = 'ok' and s.applied_hash = r.hash\")\" -ge 2 ]"

echo "=== a reseed keeps the keys of lb_ctl"
REPO=$(vm 1 'echo ~/repo')
seed() { vm 1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) ADMIN_DSN=\"host=10.10.0.1 user=postgres dbname=kea\" PYTHONPATH=/opt/k8s-appliance/lib python3 -m reconciler.seed haproxy $REPO/templates/config/haproxy.j2 --data $1' 2>&1 | tail -1"; }
vm 1 "sudo python3 -c \"import json; d = json.load(open('/etc/k8s-appliance/haproxy-data.json')); d['maxconn'] = 4097; json.dump(d, open('/tmp/lbseed.json', 'w'))\""
seed /tmp/lbseed.json >/dev/null
check "the new data is stored" "$(sql "select data ->> 'maxconn' from config_data where app_name = 'haproxy'")" 4097
check "the lb key survived the reseed" "$(sql "select data -> 'lb' ->> 'n' from config_data where app_name = 'haproxy'")" 1
check "the seed of the installer restores the data" "$(seed /etc/k8s-appliance/haproxy-data.json | grep -c seeded)" 1
check "maxconn is back" "$(sql "select data ->> 'maxconn' from config_data where app_name = 'haproxy'")" 4096
check "the lb key survived again" "$(sql "select data -> 'lb' ->> 'n' from config_data where app_name = 'haproxy'")" 1

echo "=== clean up"
# Clear through the pipeline, so that the stored render follows the data. A direct UPDATE leaves the render of the
# data of the tests above, and the next test would take that file as its base.
cat > /tmp/lbclear.py <<'PY'
import psycopg2
from appliance_common.pipeline import update_config_data
conn = psycopg2.connect("host=10.10.0.1 user=lb_ctl dbname=kea")
update_config_data(conn, "haproxy", "global", lambda d: dict(d, lb={"listeners": []}))
for node in ("admin1", "admin2"):
    update_config_data(conn, "iptables", node, lambda d: dict(d, lb_tcp_ports=[]))
PY
vm 1 "cat > /tmp/lbclear.py" < /tmp/lbclear.py; rm -f /tmp/lbclear.py
vm 1 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/lb_ctl_db_password) PYTHONPATH=/opt/k8s-appliance/lib python3 /tmp/lbclear.py' 2>&1 | tail -3"
vm 1 "sudo rm -f /tmp/lbseed.json /tmp/lbpipe.py /tmp/lbclear.py"; rm -f /tmp/lbpipe.py
echo "=== LBDBTEST END"
