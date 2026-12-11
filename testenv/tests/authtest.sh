#!/usr/bin/env bash
# Token expiry, session limits and login limits. Needs the active worker 52:54:00:00:03:01 with a
# pre-config. Stops at the first failure.
set -u -o pipefail
cd /Users/jonathanroster/Projects/K8S_Appliance
D=testenv/.state/scripts
eval "$(sed -n '/^T=/,/^if \[ -z "\${STAGE:-}" \]; then$/p' $D/d3test.sh | sed '$d')"
C=/tmp/authcookie
sql() { su_sql 1 "$1"; }
code() { curl -sk --max-time 20 -o /dev/null -w '%{http_code}' "$@"; }
me() { code -b "$1" $U/api/me; }
login_to() { code -c "$1" -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"${2:-testpass123}\"}" $U/api/login; }
# token: ask admin2's internal nginx for the worker's iPXE script, print the bootstrap token in it.
# The nginx-reconciler writes the token into the map a moment later, so wait for it.
token() { local k; k=$(vm 2 "curl -s --max-time 10 'http://10.10.0.3/ipxe/node?mac=52:54:00:00:03:01&arch=x86_64'" | grep -o '/bootstrap/[A-Za-z0-9_-]*' | head -1 | cut -d/ -f3)
  [ -n "$k" ] && wait_until 60 "token in the admin2 map" "vm 2 'sudo grep -q $k /etc/k8s-appliance/managed/nginx-bootstrap-tokens.map'" >&2; echo "$k"; }
fetch() { vm 2 "curl -s -o /dev/null -w '%{http_code}' --max-time 20 http://10.10.0.3/bootstrap/$1"; }
age() { sql "update config_data set data = jsonb_set(data, '{issued,$1}', to_jsonb(extract(epoch from now()) - $2)) where app_name = 'nginx' and scope = 'global'" >/dev/null; }
listed() { sql "select count(*) from config_data where app_name = 'nginx' and scope = 'global' and data -> 'tokens' ? '$1'"; }
# cookie FILE LOGIN_AGO SEEN_AGO: a session cookie signed with the backend key, with set times.
cookie() { local v; v=$(vm 1 "sudo bash -c '. /etc/k8s-appliance/backend-secret.env; SECRET_KEY=\$SECRET_KEY python3 -c \"
import os, time
from flask import Flask
from flask.sessions import SecureCookieSessionInterface
app = Flask(\\\"x\\\"); app.secret_key = os.environ[\\\"SECRET_KEY\\\"]
now = time.time()
print(SecureCookieSessionInterface().get_signing_serializer(app).dumps({\\\"user\\\": \\\"admin\\\", \\\"_permanent\\\": True, \\\"login_at\\\": now - $2, \\\"seen_at\\\": now - $3}))\"'")
  printf '192.168.105.250\tFALSE\t/\tTRUE\t0\tsession\t%s\n' "$v" > "$1"; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2 3 4; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
check "migration 0008" "$(sql 'select version_num from alembic_version')" 0008
sql "delete from login_failures" >/dev/null
check "worker has a pre-config" "$(sql "select pre_config is not null from worker_nodes where current_mac = '52:54:00:00:03:01'")" t

echo "=== bootstrap tokens"
# admin2 asks for the worker's tokens, so it needs a lease for the worker MAC.
sql "delete from lease4 where address = '10.10.0.3'::inet - '0.0.0.0'::inet; insert into lease4 (address, hwaddr, valid_lifetime, expire, subnet_id, state)
  values ('10.10.0.3'::inet - '0.0.0.0'::inet, decode('525400000301', 'hex'), 600, now() + interval '10 minutes', (select min(subnet_id) from lease4), 0)" >/dev/null
K=$(token); [ -n "$K" ] || { echo "FAIL no token"; exit 1; }
check "fresh token serves the script" "$(fetch $K)" 200
check "used token refused" "$(fetch $K)" 404
K=$(token)
age $K 960
check "token issued 16 minutes ago refused" "$(fetch $K)" 404
check "expired token still in the map until the next change" "$(listed $K)" 1
K2=$(token)
check "new token drops the expired one" "$(listed $K)" 0
age $K2 840
check "token issued 14 minutes ago serves the script" "$(fetch $K2)" 200
check "no token left" "$(sql "select count(*) from jsonb_object_keys((select data -> 'tokens' from config_data where app_name = 'nginx' and scope = 'global'))")" 0
check "no issue time left" "$(sql "select count(*) from jsonb_object_keys((select coalesce(data -> 'issued', '{}') from config_data where app_name = 'nginx' and scope = 'global'))")" 0
sql "delete from lease4 where address = '10.10.0.3'::inet - '0.0.0.0'::inet" >/dev/null

echo "=== sessions"
check "login" "$(login_to /tmp/auth-a)" 200
cp /tmp/auth-a /tmp/auth-copy
check "session works" "$(me /tmp/auth-a)" 200
check "logout" "$(code -b /tmp/auth-a -c /tmp/auth-a -X POST $U/api/logout)" 200
check "copied cookie refused after logout" "$(me /tmp/auth-copy)" 401
# The logout above ended every session that started before it, forged ones too.
sql "update admin_users set sessions_valid_after = null where username = 'admin'" >/dev/null
cookie /tmp/auth-c 3600 60;    check "1 hour old session, active 1 minute ago" "$(me /tmp/auth-c)" 200
cookie /tmp/auth-c 32400 60;   check "9 hour old session refused" "$(me /tmp/auth-c)" 401
cookie /tmp/auth-c 3600 1860;  check "session idle 31 minutes refused" "$(me /tmp/auth-c)" 401
cookie /tmp/auth-c 3600 1740;  check "session idle 29 minutes works" "$(me /tmp/auth-c)" 200
check "login" "$(login_to /tmp/auth-b)" 200
check "session works" "$(me /tmp/auth-b)" 200
sleep 1
vm 1 "sudo bash -c '. /etc/k8s-appliance/backend.env; cd /opt/k8s-appliance/backend && ADMIN_DSN=\"\$ADMIN_DSN\" ADMIN_PASSWORD=testpass123 PYTHONPATH=/opt/k8s-appliance/lib python3 -m app.create_user admin'" >/dev/null
check "password change ends the session" "$(me /tmp/auth-b)" 401
check "login after the password change" "$(login_to /tmp/auth-b)" 200

echo "=== login limits"
sleep 61   # the logins above used part of the nginx budget
r=""; for i in $(seq 1 16); do r="$r $(login_to /tmp/auth-x wrong)"; done
echo "16 posts at once:$r"
check "nginx limits a burst" "$(echo $r | tr ' ' '\n' | grep -c 429)" 10
sleep 61
sql "delete from login_failures" >/dev/null
sql "insert into login_failures (username, address) select 'admin', '192.168.105.1' from generate_series(1, 19)" >/dev/null
check "wrong password at 19 failures" "$(login_to /tmp/auth-x wrong)" 401
check "username refused at 20 failures" "$(login_to /tmp/auth-x)" 429
check "failure recorded with the client address" "$(sql "select count(*) from login_failures where username = 'admin' and address is not null")" 20
check "other username unaffected" "$(code -H 'Content-Type: application/json' -d '{"username":"nobody","password":"x"}' $U/api/login)" 401
sql "update login_failures set at = now() - interval '16 minutes' where username = 'admin'" >/dev/null
check "login after 15 minutes" "$(login_to /tmp/auth-x)" 200
sql "delete from login_failures" >/dev/null
for n in 1 2 3 4; do check "admin$n re-run" "$(rerun $n)" changed=0; done
echo DONE
