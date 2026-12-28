#!/usr/bin/env bash
# Lease check on /ipxe/node and /bootstrap: a bootstrap token goes only to the address Kea leased
# to the worker MAC, and the script only to the address leased to the node's MAC. Then a real
# worker reboot reaches Ready again. Needs the active worker 52:54:00:00:03:01. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
MAC=52:54:00:00:03:01; FAKE=52:54:00:00:03:09; A3=10.10.0.3
lease() { sql "delete from lease4 where address = '$A3'::inet - '0.0.0.0'::inet; insert into lease4 (address, hwaddr, valid_lifetime, expire, subnet_id, state)
  values ('$A3'::inet - '0.0.0.0'::inet, decode('${1//:/}', 'hex'), 600, now() + interval '10 minutes', (select min(subnet_id) from lease4), 0)" >/dev/null; }
unlease() { sql "delete from lease4 where address = '$A3'::inet - '0.0.0.0'::inet" >/dev/null; }
ipxe() { vm 2 "curl -s -w '\n%{http_code}' --max-time 10 'http://$A3/ipxe/node?mac=$MAC&arch=$IPXE_ARCH'"; }
fetch() { vm 2 "curl -s -o /dev/null -w '%{http_code}' --max-time 20 http://$A3/bootstrap/$1"; }
ntokens() { sql "select count(*) from jsonb_object_keys((select data -> 'tokens' from config_data where app_name = 'nginx' and scope = 'global'))"; }
ID=$(sql "select node_id from worker_nodes where current_mac = '$MAC' and pre_config is not null")
[ -n "$ID" ] || { echo "FAIL no active worker with a pre-config"; exit 1; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
fi
unlease
before=$(ntokens)

echo "=== /ipxe/node"
check "no lease: refused" "$(ipxe | tail -1)" 403
lease $FAKE
check "lease for another MAC: refused" "$(ipxe | tail -1)" 403
check "no token issued" "$(ntokens)" "$before"
lease $MAC
R=$(ipxe)
check "lease for the worker MAC: served" "$(echo "$R" | tail -1)" 200
K=$(echo "$R" | grep -o '/bootstrap/[A-Za-z0-9_-]*' | head -1 | cut -d/ -f3)
[ -n "$K" ] || { echo "FAIL no token in the script"; exit 1; }
wait_until 60 "token in the admin2 map" "vm 2 'sudo grep -q $K /etc/k8s-appliance/managed/nginx-bootstrap-tokens.map'"

echo "=== /bootstrap"
unlease
check "no lease: refused" "$(fetch $K)" 403
lease $FAKE
check "lease for another MAC: refused" "$(fetch $K)" 403
check "token kept after the refusals" "$(sql "select data -> 'tokens' ? '$K' from config_data where app_name = 'nginx' and scope = 'global'")" t
lease $MAC
check "lease for the worker MAC: served" "$(fetch $K)" 200
unlease

echo "=== real worker reboot"
since=$(date -u '+%Y-%m-%d %H:%M:%S')
# An HVF worker is back in about 60 s, before k3s marks it not Ready. A new fetch of the bootstrap script in the
# serial log shows the new boot.
boots() { grep -ac 'fetched http://.*/bootstrap/' $S/worker.log; }
b0=$(boots)
echo system_reset | nc -U -w 2 $S/worker.mon >/dev/null 2>&1
wait_until 600 "worker booted again" "[ \"\$(boots)\" -gt $b0 ]"
wait_until 1200 "worker Ready again" "[ \"\$(sql \"select k8s_ready from worker_nodes where node_id = '$ID'\")\" = t ]"
ok=0; for n in $(admins); do vm $n "sudo awk '/GET \/bootstrap\/.* 200 /' /var/log/nginx/access.log" | grep -v "^$A3 " | grep -q . && ok=1; done
check "the worker fetched its script from its own address" "$ok" 1
check "no token left" "$(ntokens)" 0
rerun_all
echo DONE
