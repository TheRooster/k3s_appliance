#!/usr/bin/env bash
# Admin UI users and the disk report of an admin node, on admin1 of a cluster with one admin node. A user adds a
# second user, who signs in, changes their password and keeps their session. A deleted user's session ends. Then the
# recovery command of docs/operations.md sets the admin password, and k8s-node-sync reports how full the disks are and
# the appliance build.
# SKIP_DEPLOY=1 skips the copy and the install run. Stops at the first failure. Every wait has a limit.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" ${3:+-d "$3"} "$U$2"; }
# The same call with the cookie jar of the second user.
J=$(mktemp)
trap 'rm -f "$J"' EXIT
call2() { curl -sk --max-time 20 -b "$J" -c "$J" -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' \
  -o /dev/null -w '%{http_code}' -X "$1" ${3:+-d "$3"} "$U$2"; }
cleanup() { sql "delete from admin_users where username = 'usertest'; delete from login_failures where username = 'usertest'" >/dev/null; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "login" "$(login)" 200
cleanup
# The audit rows of this run come after this one.
FIRST=$(sql "select coalesce(max(audit_id), 0) from audit_log")

echo "=== add a user"
check "add usertest" "$(call POST /api/users '{"username": "usertest", "password": "first password"}')" 201
check "the name again" "$(call POST /api/users '{"username": "usertest", "password": "other password"}')" 409
check "short password" "$(call POST /api/users '{"username": "usertest2", "password": "short"}')" 400
check "listed" "$(api "$U/api/users" | python3 -c 'import json,sys; print([u["username"] for u in json.load(sys.stdin)["users"] if not u["me"]])')" "['usertest']"
# The external nginx takes 10 login posts a minute, 5 at once. A pause before each later post stays under that.
sleep 6
check "usertest signs in" "$(call2 POST /api/login '{"username": "usertest", "password": "first password"}')" 200

echo "=== change the own password"
check "wrong current password" "$(call2 POST /api/password '{"current": "wrong password", "new": "second password"}')" 403
check "counted as a failed login" "$(sql "select count(*) from login_failures where username = 'usertest'")" 1
check "change" "$(call2 POST /api/password '{"current": "first password", "new": "second password"}')" 200
check "session goes on" "$(call2 GET /api/me)" 200
sleep 6
check "old password refused" "$(curl -sk -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' \
  -d '{"username": "usertest", "password": "first password"}' "$U/api/login")" 401
sleep 6
check "new password works" "$(curl -sk -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' \
  -d '{"username": "usertest", "password": "second password"}' "$U/api/login")" 200

echo "=== delete"
check "nobody deletes themselves" "$(call DELETE /api/users/admin)" 400
check "delete usertest" "$(call DELETE /api/users/usertest)" 204
check "its session ends" "$(call2 GET /api/me)" 401
check "audit rows" "$(sql "select string_agg(action, ',' order by audit_id) from audit_log where audit_id > $FIRST and action in ('add user', 'change password', 'delete user')")" \
  "add user,change password,delete user"
check "no password in the audit rows" "$(sql "select count(*) from audit_log where detail::text ilike '%password%'")" 0

echo "=== the recovery command of the docs"
# The docs command, with the password on stdin in place of the prompt.
printf '%s\n' "$TEST_ADMIN_PASSWORD" | vm 1 "sudo bash -c 'read -rsp \"New password: \" ADMIN_PASSWORD; echo; export ADMIN_PASSWORD
  . /etc/k8s-appliance/backend.env; cd /opt/k8s-appliance/backend
  ADMIN_DSN=\"\$ADMIN_DSN\" PYTHONPATH=/opt/k8s-appliance/lib python3 -m app.create_user admin'" >/dev/null 2>&1 \
  || { echo "FAIL recovery command"; exit 1; }
check "the old admin session ends" "$(call GET /api/me)" 401
sleep 6
check "login with the set password" "$(login)" 200

echo "=== disk report"
wait_until 120 "k8s-node-sync reports the disks" "[ -n \"\$(sql \"select state from admin_services where node_id = 'admin1' and service = 'disk'\")\" ]"
check "disk state" "$(sql "select state from admin_services where node_id = 'admin1' and service = 'disk'")" ok
check "root filesystem listed" "$(sql "select count(*) from admin_services, jsonb_array_elements(detail->'mounts') m where node_id = 'admin1' and service = 'disk' and m->>'path' = '/'")" 1
# The used percent of / as df counts it, within 2 points of the report.
want=$(vm 1 "df --output=size,avail -B1 / | tail -1" | awk '{printf "%d", 100 * ($1 - $2) / $1}')
got=$(sql "select (m->>'used_pct')::numeric::int from admin_services, jsonb_array_elements(detail->'mounts') m where node_id = 'admin1' and service = 'disk' and m->>'path' = '/'")
check "used percent of / as df counts it" "$([ $((got - want)) -le 2 ] && [ $((want - got)) -le 2 ] && echo near || echo "$got vs $want")" near

echo "=== build report"
# The hash of the repository admin1 was installed from, as the common role computes it.
want=$(vm 1 "cd ~/repo && find installer templates backend reconciler appliance_common migrations alembic.ini worker-images/hook \
  -type f ! -path '*/__pycache__/*' ! -name '._*' | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-64")
check "build file holds the repository hash" "$(vm 1 'cat /etc/k8s-appliance/build')" "$want"
wait_until 120 "k8s-node-sync reports the build" "[ \"\$(sql \"select detail->>'build' from admin_services where node_id = 'admin1' and service = 'build'\")\" = $want ]"
check "build state" "$(sql "select state from admin_services where node_id = 'admin1' and service = 'build'")" ok
cleanup
echo DONE
