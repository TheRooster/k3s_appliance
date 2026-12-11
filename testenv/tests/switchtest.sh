#!/usr/bin/env bash
# J4: Patroni switchover to TARGET (default admin2) moves the internal VIP there within 10 s,
# and the services that write through the VIP keep working. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; TARGET=${TARGET:-admin2}; N=${TARGET#admin}
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
leader=$(vm 1 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"][0])')
echo "leader before: $leader"
[ "$leader" != "$TARGET" ] || { echo "FAIL $TARGET leads already"; exit 1; }
vm 1 "sudo patronictl -c /etc/patroni/config.yml switchover --leader $leader --candidate $TARGET --force" | tail -2
start=$SECONDS
until vm "$N" 'ip -o -4 addr show | grep -q " 10.10.0.1/"'; do
  [ $((SECONDS - start)) -lt 30 ] || { echo "FAIL internal VIP not on $TARGET after 30 s"; exit 1; }
  sleep 1
done
t=$((SECONDS - start)); echo "internal VIP on $TARGET after about $t s (includes the switchover itself)"
[ $t -le 10 ] && echo "PASS VIP moved within 10 s" || { echo "FAIL VIP took $t s"; exit 1; }
for n in 1 2 3; do
  [ -f "testenv/.state/$([ $n = 1 ] && echo admin || echo admin$n).pid" ] || continue
  [ "$n" = "$N" ] && continue
  check "VIP gone from admin$n" "$(vm $n 'ip -o -4 addr show | grep -c " 10.10.0.1/"')" 0
done
sleep 15
check "write through the VIP" "$(vm 1 'sudo bash -c ". /etc/k8s-appliance/backend.env; psql -w \"\$ADMIN_DSN\" -tAc \"select pg_is_in_recovery()\""')" f
check "admin UI login on the external VIP" "$(curl -sk -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d '{"username":"admin","password":"testpass123"}' https://192.168.105.250:8443/api/login)" 200
check "kea running on admin1" "$(vm 1 'systemctl is-active kea-dhcp4-server')" active
check "reconcilers ok after the switchover" "$(vm 1 'sudo bash -c ". /etc/k8s-appliance/backend.env; psql -w \"\$ADMIN_DSN\" -tAc \"select count(*) from config_apply_status where status <> '"'"'ok'"'"'\""')" 0
echo DONE
