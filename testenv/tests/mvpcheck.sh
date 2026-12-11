#!/usr/bin/env bash
# MVP plan acceptance checks (specs/mvp-project-plan.md) that run against the live 4-node cluster
# without changing it for good. Each check names its task. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
sql() { su_sql 2 "$1"; }
P='sudo patronictl -c /etc/patroni/config.yml'
leader() { vm 2 "$P list -f json" | python3 -c 'import json,sys; print(next(m["Member"] for m in json.load(sys.stdin) if m["Role"] == "Leader"))'; }
replica() { vm 2 "$P list -f json" | python3 -c 'import json,sys; print(next(m["Member"] for m in json.load(sys.stdin) if m["Role"] != "Leader"))'; }
num() { echo "${1#admin}"; }
# nginx_data PY: change admin2's view of the nginx global data through the write path. PY maps d to new data.
SP=/private/tmp/claude-501/s/092159987767/scratchpad/mvp-nginx.py
cat > $SP <<'PY'
import os, sys, psycopg2
from reconciler.pipeline import update_config_data
change = eval("lambda d: " + sys.stdin.read())
try:
    print(update_config_data(psycopg2.connect(os.environ["ADMIN_DSN"]), "nginx", "global", change))
except ValueError as exc:
    print(exc)
PY
vm 2 'cat > /tmp/mvp-nginx.py' < $SP
nginx_data() { printf '%s' "$1" | vm 2 "sudo bash -c '. /etc/k8s-appliance/backend.env; ADMIN_DSN=\"\$ADMIN_DSN\" PYTHONPATH=/opt/k8s-appliance/lib python3 /tmp/mvp-nginx.py'"; }
MAP=/etc/k8s-appliance/managed/nginx-bootstrap-tokens.map
ip2=$(ip_of 2 2)
cleanup() {
  nginx_data 'dict(d, tokens={k: v for k, v in d.get("tokens", {}).items() if not k.startswith(("mvpcheck", "bad;"))})' >/dev/null
  vm 2 'sudo systemctl start nginx-reconciler'
  vm 2 'sudo k3s kubectl delete pod -n default mvp-plain mvp-tolerant --ignore-not-found --wait=false' >/dev/null
}
trap cleanup EXIT

echo "=== Task 1, 2: migrations"
check "T2 schema at head" "$(sql "select version_num from alembic_version")" 0010
check "T2 re-run is a no-op" "$(rerun 2)" changed=0
check "T2 kea schema version" "$(vm 2 "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) kea-admin db-version pgsql -u postgres -p \$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) -h 10.10.0.1 -n kea'" | tail -1 | grep -c '^[0-9][0-9]*\.[0-9]')" 1

echo "=== Task 3: etcd"
for n in 1 2 3 4; do check "T3 etcd active on admin$n" "$(vm $n 'systemctl is-active etcd')" active; done
check "T3 every member healthy" "$(vm 2 "$E --endpoints https://$ip2:2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" 4
check "T3 member list" "$(vm 2 "$E --endpoints https://$ip2:2379 member list" | grep -c started)" 4

echo "=== Task 4: Patroni"
check "T4 one leader, all running" "$(vm 2 "$P list -f json" | python3 -c 'import json,sys; m=json.load(sys.stdin); print(sum(x["Role"]=="Leader" for x in m), all(x["State"] in ("running","streaming") for x in m))')" "1 True"
check "T4 psql through the VIP" "$(sql 'select 1')" 1
r=$(replica); rn=$(num $r); echo "killing the postmaster on replica $r"
vm $rn "sudo bash -c 'kill -9 \$(head -1 \$(awk \"/data_dir:/ {print \\\$2}\" /etc/patroni/config.yml)/postmaster.pid)'"
all_running() { vm 2 "$P list -f json" | python3 -c 'import json,sys; m=json.load(sys.stdin); sys.exit(0 if len(m) == 4 and all(x["State"] in ("running", "streaming") for x in m) else 1)'; }
local_psql() { [ "$(vm $rn 'sudo -u postgres psql -tAc "select 1"')" = 1 ]; }
sleep 5
wait_until 120 "T4 Patroni restarted Postgres on $r" "all_running && local_psql"

echo "=== Task 5, 6, 7: Kea, TFTP, internal nginx"
for n in 1 2 3 4; do check "T5 Kea DHCPv4 active on admin$n" "$(vm $n 'systemctl list-units --no-legend "kea-dhcp4*" "isc-kea-dhcp4*"' | awk '{print $3, $4}')" "active running"; done
check "T5 worker lease in the lease table" "$(sql "select count(*) from lease4 where hwaddr = decode('525400000301', 'hex') and state = 0")" 1
f=$(vm 2 'sudo find /srv/tftp -maxdepth 1 -type f -name "*.kpxe" | head -1'); echo "tftp file: $f"
# From admin2 itself: another admin node's firewall drops the TFTP data, which comes from a new port.
# Workers have no firewall, and the worker PXE boots over TFTP on every boot.
check "T6 TFTP get on the internal address" "$(vm 2 "curl -s -o /dev/null -w '%{size_download}' tftp://$ip2/$(basename "$f")" | grep -c '^[1-9]')" 1
check "T7 boot.ipxe over HTTP" "$(vm 1 "curl -s http://$ip2/ipxe/boot.ipxe" | head -1)" '#!ipxe'
check "T7 nginx -t" "$(vm 2 'sudo nginx -t 2>&1' | grep -c 'test is successful')" 1
check "T7 unknown token refused" "$(vm 1 "curl -s -o /dev/null -w '%{http_code}' http://$ip2/bootstrap/mvpcheck-guessed")" 404

echo "=== Task 8: iptables"
check "T8 rendered rules pass --test" "$(vm 2 'sudo iptables-restore --test --noflush /etc/k8s-appliance/iptables.rules && echo ok')" ok
check "T8 masquerade for the internal CIDR" "$(vm 2 'sudo iptables -t nat -S' | grep -c 'APPL.*10.10.0.0/24.*MASQUERADE')" 1
check "T8 worker reached the internet through NAT (k3s from get.k3s.io)" "$(vm 2 'sudo k3s kubectl get node node-b314cd51 --no-headers' | awk '{print $2}')" Ready

echo "=== Task 9: keepalived"
for n in 1 2 3 4; do check "T9 keepalived active on admin$n" "$(vm $n 'systemctl is-active keepalived')" active; done
holders=0; for n in 1 2 3 4; do holders=$((holders + $(vm $n 'ip -o -4 addr' | grep -c ' 10.10.0.1/'))); done
check "T9 internal VIP on exactly one node" "$holders" 1
check "T9 Postgres at the VIP" "$(vm 2 "timeout 5 bash -c '</dev/tcp/10.10.0.1/5432' && echo open")" open
check "T9 admin UI at the external VIP" "$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 $U/ui/)" 200

echo "=== Task 10: k3s"
check "T10 admin nodes Ready control-plane" "$(vm 2 'sudo k3s kubectl get nodes -l node-role.kubernetes.io/control-plane --no-headers' | awk '$2 == "Ready"' | wc -l | tr -d ' ')" 4
check "T10 NoSchedule taint on admin2" "$(vm 2 "sudo k3s kubectl get node admin2 -o jsonpath='{.spec.taints[*].effect}'" | grep -c NoSchedule)" 1
pod() { printf '%s' "{\"apiVersion\":\"v1\",\"kind\":\"Pod\",\"metadata\":{\"name\":\"$1\",\"namespace\":\"default\"},\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"admin2\"},$2\"containers\":[{\"name\":\"c\",\"image\":\"docker.io/library/busybox:stable\",\"command\":[\"sleep\",\"600\"]}]}}" | vm 2 'sudo k3s kubectl apply -f -' >/dev/null; }
pod mvp-plain ""
pod mvp-tolerant '"tolerations":[{"operator":"Exists"}],'
wait_until 240 "T10 tolerant pod Running on admin2" "[ \"\$(vm 2 \"sudo k3s kubectl get pod -n default mvp-tolerant -o jsonpath='{.status.phase}'\")\" = Running ]"
check "T10 pod without toleration stays Pending" "$(vm 2 "sudo k3s kubectl get pod -n default mvp-plain -o jsonpath='{.status.phase}'")" Pending

echo "=== Task 11: reconcilers"
t0=$(date +%s)
check "T11 write a token" "$(nginx_data 'dict(d, tokens=dict(d.get("tokens", {}), mvpcheck1="00000000-0000-0000-0000-000000000000"))')" True
for _ in $(seq 20); do vm 2 "sudo grep -q mvpcheck1 $MAP" && break; sleep 0.5; done
dt=$(( $(date +%s) - t0 )); echo "live on admin2 after about $dt s, SSH round trips included"
check "T11 NOTIFY path applied it" "$(vm 2 "sudo grep -c mvpcheck1 $MAP")" 1
vm 2 'sudo systemctl stop nginx-reconciler'
nginx_data 'dict(d, tokens=dict(d.get("tokens", {}), mvpcheck2="00000000-0000-0000-0000-000000000000"))' >/dev/null
sleep 3; check "T11 stopped reconciler did not apply" "$(vm 2 "sudo grep -c mvpcheck2 $MAP")" 0
vm 2 'sudo systemctl start nginx-reconciler'
wait_until 60 "T11 converged after restart" "vm 2 \"sudo grep -q mvpcheck2 $MAP\""
vm 2 "echo 'handedit x;' | sudo tee -a $MAP >/dev/null"
sql "select pg_notify('config_changed', '{\"app\": \"nginx\", \"scope\": \"global\"}')" >/dev/null
wait_until 60 "T11 hand edit reverted" "[ \"\$(vm 2 \"sudo grep -c handedit $MAP\")\" = 0 ]"
before=$(vm 2 "sudo sha256sum $MAP")
nginx_data 'dict(d, tokens=dict(d.get("tokens", {}), **{"bad;token": "x"}))' >/dev/null
wait_until 60 "T11 invalid data gives status error" "[ \"\$(sql \"select status from config_apply_status where app_name = 'nginx' and node_id = 'admin2'\")\" = error ]"
check "T11 live file unchanged" "$(vm 2 "sudo sha256sum $MAP")" "$before"
check "T11 nginx still passes -t" "$(vm 2 'sudo nginx -t 2>&1' | grep -c 'test is successful')" 1
nginx_data 'dict(d, tokens={k: v for k, v in d.get("tokens", {}).items() if not k.startswith(("mvpcheck", "bad;"))})' >/dev/null
wait_until 60 "T11 back to ok" "[ \"\$(sql \"select status from config_apply_status where app_name = 'nginx' and node_id = 'admin2'\")\" = ok ]"
check "T11 iptables-reconciler runs as root" "$(vm 2 'systemctl show -p User --value iptables-reconciler' | sed 's/^$/root/')" root
for a in nginx haproxy keepalived; do check "T11 $a-reconciler user" "$(vm 2 "systemctl show -p User --value $a-reconciler" | grep -vc '^$\|^root$')" 1; done

echo "=== Task 12: haproxy, external nginx"
check "T12 haproxy -c" "$(vm 2 'sudo haproxy -c -f /etc/haproxy/haproxy.cfg 2>&1' | grep -c 'valid')" 1
check "T12 backend from outside" "$(curl -sk --max-time 10 $U/api/me | grep -c 'authentication required')" 1

echo "=== Task 13: auth, failover"
check "T13 bad password refused" "$(api -o /dev/null -w '%{http_code}' -d '{"username":"admin","password":"wrong-password"}' $U/api/login)" 401
check "T13 good password" "$(login)" 200
started=$(for n in 1 2 3 4; do vm $n 'systemctl show -p ActiveEnterTimestampMonotonic --value k8s-admin-backend'; done | tr '\n' ' ')
old=$(leader); echo "switchover away from $old"
vm 2 "$P switchover --force" >/dev/null 2>&1
wait_until 120 "T13 new Patroni leader" "[ \"\$(leader)\" != $old ]"
wait_until 120 "T13 backend answers after the failover" "[ \"\$(api -o /dev/null -w '%{http_code}' $U/api/nodes)\" = 200 ]"
check "T13 no backend restart" "$(for n in 1 2 3 4; do vm $n 'systemctl show -p ActiveEnterTimestampMonotonic --value k8s-admin-backend'; done | tr '\n' ' ')" "$started"
echo "ALL PASS"
