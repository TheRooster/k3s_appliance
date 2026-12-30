#!/usr/bin/env bash
# Admin UI users and the disk report of an admin node, on admin1 of a cluster with one admin node. The admin adds a
# second user with the apps role, who signs in, is refused changes of the workers and admin roles, changes their
# password and keeps their session. A change of roles applies at the next request. A role of the admin's own makes,
# with a scope of one pool, lets the user read and change that pool only. A deleted user's session ends. Then the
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
cleanup() { sql "delete from admin_users where username = 'usertest'; delete from login_failures where username = 'usertest';
  delete from roles where name = 'pooltest'; delete from node_pools where name in ('rolestest', 'rolestest2')" >/dev/null; }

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
check "the installed admin holds admin" "$(sql "select string_agg(role, ',') from user_roles where username = 'admin'")" admin
check "add usertest" "$(call POST /api/users '{"username": "usertest", "password": "first password", "roles": ["apps"]}')" 201
check "the name again" "$(call POST /api/users '{"username": "usertest", "password": "other password", "roles": ["apps"]}')" 409
check "short password" "$(call POST /api/users '{"username": "usertest2", "password": "short", "roles": ["apps"]}')" 400
check "no roles" "$(call POST /api/users '{"username": "usertest2", "password": "long enough"}')" 400
check "listed" "$(api "$U/api/users" | python3 -c 'import json,sys; print([u["username"] for u in json.load(sys.stdin)["users"] if not u["me"]])')" "['usertest']"
# The external nginx takes 10 login posts a minute, 5 at once. A pause before each later post stays under that.
sleep 6
check "usertest signs in" "$(call2 POST /api/login '{"username": "usertest", "password": "first password"}')" 200

echo "=== roles"
check "apps user reads pools" "$(call2 GET /api/pools)" 200
check "apps user may not add a pool" "$(call2 POST /api/pools '{"name": "rolestest"}')" 403
check "apps user may not add an SSH key" "$(call2 POST /api/ssh-keys '{}')" 403
check "apps user may not set roles" "$(call2 PUT /api/users/usertest/roles '{"roles": ["admin"]}')" 403
check "apps user reaches the apps route" "$(call2 POST /api/apps '{}')" 400
check "admin keeps admin" "$(call PUT /api/users/admin/roles '{"roles": ["apps"]}')" 400
check "admin sets workers" "$(call PUT /api/users/usertest/roles '{"roles": ["workers"]}')" 200
check "workers user may not change apps" "$(call2 POST /api/apps '{}')" 403
check "workers user reaches the pools route" "$(call2 POST /api/pools '{}')" 400
check "no pool was made" "$(sql "select count(*) from node_pools where name = 'rolestest'")" 0

echo "=== a role with a scope"
GRANTS='[{"object": "Pool", "action": "read", "scope": "rolestest"}, {"object": "Pool", "action": "write", "scope": "rolestest"}]'
check "the built-in admin role cannot change" "$(call PUT /api/roles/admin "{\"grants\": $GRANTS}")" 400
check "an unknown object is refused" "$(call POST /api/roles '{"name": "pooltest", "grants": [{"object": "Nope", "action": "read"}]}')" 400
check "admin makes role pooltest" "$(call POST /api/roles "{\"name\": \"pooltest\", \"description\": \"one pool\", \"grants\": $GRANTS}")" 201
check "pooltest is listed" "$(api "$U/api/roles" | python3 -c 'import json,sys; print([(r["name"], len(r["grants"])) for r in json.load(sys.stdin)["roles"] if r["name"] == "pooltest"])')" "[('pooltest', 2)]"
check "admin gives usertest pooltest" "$(call PUT /api/users/usertest/roles '{"roles": ["pooltest"]}')" 200
check "usertest may not make roles" "$(call2 POST /api/roles '{"name": "mine", "grants": []}')" 403
check "usertest makes pool rolestest" "$(call2 POST /api/pools '{"name": "rolestest", "labels": {"t": "1"}}')" 201
check "usertest may not make another pool" "$(call2 POST /api/pools '{"name": "rolestest2", "labels": {"t": "1"}}')" 403
check "admin makes rolestest2" "$(call POST /api/pools '{"name": "rolestest2", "labels": {"t": "2"}}')" 201
check "usertest sees its pool only" "$(curl -sk --max-time 20 -b "$J" -H 'Sec-Fetch-Site: same-origin' "$U/api/pools" | python3 -c 'import json,sys; print([p["name"] for p in json.load(sys.stdin)["pools"]])')" "['rolestest']"
check "usertest may not delete its pool" "$(call2 DELETE /api/pools/rolestest)" 403
check "usertest may not read apps" "$(call2 GET /api/apps)" 403
check "a deleted role leaves the user" "$(call DELETE /api/roles/pooltest)" 204
check "usertest has no role" "$(sql "select count(*) from user_roles where username = 'usertest'")" 0
check "usertest is refused the pool now" "$(call2 GET /api/pools)" 403
check "admin gives usertest apps again" "$(call PUT /api/users/usertest/roles '{"roles": ["apps"]}')" 200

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
check "audit rows" "$(sql "select string_agg(action, ',' order by audit_id) from audit_log where audit_id > $FIRST and action in ('add user', 'change user roles', 'create role', 'delete role', 'change password', 'delete user')")" \
  "add user,change user roles,create role,change user roles,delete role,change user roles,change password,delete user"
check "no password in the audit rows" "$(sql "select count(*) from audit_log where detail::text ilike '%password%'")" 0

echo "=== the recovery command of the docs"
# The docs command, with the password on stdin in place of the prompt.
printf '%s\n' "$TEST_ADMIN_PASSWORD" | vm 1 "sudo bash -c 'read -rsp \"New password: \" ADMIN_PASSWORD; echo; export ADMIN_PASSWORD
  . /etc/k8s-appliance/backend.env; cd /opt/k8s-appliance/backend
  ADMIN_DSN=\"\$ADMIN_DSN\" PYTHONPATH=/opt/k8s-appliance/lib python3 -m app.create_user admin'" >/dev/null 2>&1 \
  || { echo "FAIL recovery command"; exit 1; }
check "the old admin session ends" "$(call GET /api/me)" 401
check "admin still holds admin" "$(sql "select string_agg(role, ',') from user_roles where username = 'admin'")" admin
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
