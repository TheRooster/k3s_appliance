#!/usr/bin/env bash
# Inventory lease check: /inventory/discover, /heartbeat and /complete accept a post only from the
# address Kea leased to the MAC the post is about. Deploys to admin1 to admin4, posts from admin2
# (no lease, then a fake lease for another MAC), then boots a real worker to active and Ready.
# Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
MAC=52:54:00:00:03:01
node_of() { su_sql 1 "select node_id from worker_nodes where current_mac = '$MAC'" | tr -d '[:space:]'; }
# boot_active: use the worker when it is active and Ready, else boot it to active and Ready. Prints the node id.
boot_active() {
  local id; id=$(node_of)
  if [ -n "$id" ] && [ "$(su_sql 1 "select status || '|' || k8s_ready from worker_nodes where node_id='$id'")" = 'active|true' ]; then
    echo "$id"; return
  fi
  join_worker "" $MAC
}
C=/tmp/leasecookie
# post PATH JSON [HEADER]: post from admin2 to its own internal nginx (10.10.0.3), print the HTTP code.
post() { vm 2 "curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H 'Content-Type: application/json' ${3:+-H '$3'} -d '$2' http://10.10.0.3$1"; }
FAKE=52:54:00:00:03:09

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
fi
# The inventory, iPXE and bootstrap locations each pass it.
check "nginx passes the client address" "$(vm 1 'sudo grep -c "X-Real-IP \$remote_addr" /etc/nginx/conf.d/k8s-appliance-internal.conf')" 3

if [ "${STAGE:-}" != fake ]; then
echo "=== posts from an address with no lease"
check "discover refused" "$(post /inventory/discover "{\"mac\": \"$FAKE\"}")" 403
check "discover with a forged X-Real-IP refused" "$(post /inventory/discover "{\"mac\": \"$FAKE\"}" 'X-Real-IP: 10.10.0.200')" 403
check "heartbeat refused" "$(post /inventory/heartbeat "{\"mac\": \"$MAC\"}")" 403
check "no row for the fake MAC" "$(su_sql 1 "select count(*) from worker_nodes where current_mac = '$FAKE'")" 0

echo "=== real worker boots to active"
ID=$(boot_active)
[ -n "$ID" ] || { echo "FAIL no node id"; exit 1; }
echo "worker $ID"
check "worker lease is for its MAC" "$(su_sql 1 "select encode(hwaddr, 'hex') from lease4 where state = 0 and expire > now()" | grep -c "^${MAC//:/}$")" 1
else ID=$(node_of); echo "worker $ID"; fi

echo "=== posts from admin2 with a fake lease for another MAC"
SUB=$(su_sql 1 "select subnet_id from lease4 where state = 0 limit 1")
su_sql 1 "insert into lease4 (address, hwaddr, valid_lifetime, expire, subnet_id, state) values ('10.10.0.3'::inet - '0.0.0.0'::inet, decode('${FAKE//:/}', 'hex'), 600, now() + interval '10 minutes', $SUB, 0)" >/dev/null
check "fake lease present" "$(su_sql 1 "select count(*) from lease4 where address = '10.10.0.3'::inet - '0.0.0.0'::inet")" 1
check "heartbeat for the worker MAC refused" "$(post /inventory/heartbeat "{\"mac\": \"$MAC\"}")" 403
check "discover for the worker MAC refused" "$(post /inventory/discover "{\"mac\": \"$MAC\"}")" 403
check "complete for the worker UUID refused" "$(post /inventory/complete "{\"node_id\": \"$ID\"}")" 403
check "heartbeat for the leased MAC passes the check (404, unknown MAC)" "$(post /inventory/heartbeat "{\"mac\": \"$FAKE\"}")" 404
# A worker heartbeats only before its bootstrap reboot, so the accepted heartbeat uses the fake lease.
su_sql 1 "update lease4 set hwaddr = decode('${MAC//:/}', 'hex') where address = '10.10.0.3'::inet - '0.0.0.0'::inet" >/dev/null
check "heartbeat for the worker MAC from its leased address" "$(post /inventory/heartbeat "{\"mac\": \"$MAC\"}")" 200
su_sql 1 "delete from lease4 where address = '10.10.0.3'::inet - '0.0.0.0'::inet" >/dev/null
check "worker still active and Ready" "$(su_sql 1 "select status || '|' || k8s_ready from worker_nodes where node_id = '$ID'")" "active|true"
rerun_all
echo DONE
