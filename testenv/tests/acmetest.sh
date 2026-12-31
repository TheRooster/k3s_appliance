#!/usr/bin/env bash
# The admin UI certificate (security review finding 5): an upload, then ACME with a DNS-01 challenge, a forced
# renewal, and back to self-signed. Pebble, the test CA of Let's Encrypt, runs on admin1 for the test with its DNS
# server pebble-challtestsrv, and a small shim turns lego's httpreq calls into TXT records there.
# Also checks the HSTS header, the hidden nginx version and the backend sandbox (findings 8 and 9).
# Needs one installed admin node. Fetches Pebble v2.10.3 from GitHub, checked by SHA-256.
. "$(dirname "$0")/lib.sh"
SERVED="openssl s_client -connect 192.168.105.250:8443 -servername ui.example.com </dev/null 2>/dev/null"
served() { eval "$SERVED" | openssl x509 -noout "$@" 2>/dev/null; }
tls() { api $U/api/tls; }
field() { python3 -c "import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1]))" "$1"; }
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT

check "login" "$(login)" 200

echo "=== Pebble on admin1"
vm 1 'sudo bash -s' <<'EOF' | tail -3
set -e
case $(uname -m) in
  aarch64) a=arm64 p=1dc8fa9b1dd68529eb62fe685d3a40d5929cea8a17fefbff0940aed0901a1a47
           c=3e8af6b09afbe06f8274caeeabccf4972fd433226d6592e6cc7bf90006cc1982 ;;
  x86_64)  a=amd64 p=7e33cf3e426b67e9e647c44e8cc91683caa8ab331f7a99e5e27fcee291c4c7e2
           c=00b2c5ef525cd8ad56cda898a7cac6169a10b0fd3f2a7456fe0cec92e7b36cb6 ;;
esac
systemctl stop acmetest-pebble acmetest-dns acmetest-shim 2>/dev/null || true
systemctl reset-failed acmetest-pebble acmetest-dns acmetest-shim 2>/dev/null || true
d=/opt/acmetest; rm -rf $d; mkdir -p $d/dl; cd $d/dl
for n in pebble pebble-challtestsrv; do
  curl -fsSL --retry 3 -o $n.tgz https://github.com/letsencrypt/pebble/releases/download/v2.10.3/$n-linux-$a.tar.gz
done
printf '%s  pebble.tgz\n%s  pebble-challtestsrv.tgz\n' $p $c | sha256sum -c --quiet
for n in pebble pebble-challtestsrv; do tar -xzf $n.tgz; install -m 0755 $n-linux-$a/linux/$a/$n $d/$n; done
cd $d
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 -subj /CN=pebble \
  -addext subjectAltName=IP:127.0.0.1 -keyout key.pem -out cert.pem 2>/dev/null
cat > pebble.json <<'J'
{"pebble": {"listenAddress": "127.0.0.1:14000", "managementListenAddress": "127.0.0.1:15000",
 "certificate": "/opt/acmetest/cert.pem", "privateKey": "/opt/acmetest/key.pem", "httpPort": 5002, "tlsPort": 5001,
 "ocspResponderURL": "", "externalAccountBindingRequired": false}}
J
cat > shim.py <<'P'
import json, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        path, data = ("/set-txt", {"host": body["fqdn"], "value": body["value"]}) if self.path == "/present" \
            else ("/clear-txt", {"host": body["fqdn"]})
        urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8055" + path, json.dumps(data).encode()))
        self.send_response(200); self.end_headers()
HTTPServer(("127.0.0.1", 8056), H).serve_forever()
P
systemd-run -q --unit acmetest-dns $d/pebble-challtestsrv -dnsserver 127.0.0.1:8053 -http01 "" -https01 "" \
  -tlsalpn01 "" -doh "" -management 127.0.0.1:8055
systemd-run -q --unit acmetest-pebble -E PEBBLE_VA_NOSLEEP=1 -E PEBBLE_WFE_NONCEREJECT=0 \
  $d/pebble -config $d/pebble.json -dnsserver 127.0.0.1:8053
systemd-run -q --unit acmetest-shim python3 $d/shim.py
for i in $(seq 30); do curl -sf --cacert cert.pem https://127.0.0.1:14000/dir >/dev/null && break; sleep 1; done
curl -sf --cacert cert.pem https://127.0.0.1:14000/dir >/dev/null && echo "pebble up"
EOF
# Pebble keeps no state over a restart, so an ACME account from an earlier run is gone.
su_sql 1 "update tls_settings set acme_state = NULL" >/dev/null
check "Pebble answers" "$(vm 1 'curl -s -o /dev/null -w %{http_code} --cacert /opt/acmetest/cert.pem https://127.0.0.1:14000/dir')" 200
vm 1 'cat /opt/acmetest/cert.pem' > "$W/pebble-listener.pem"

echo "=== upload"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 5 -subj /CN=up.example.com \
  -addext subjectAltName=DNS:up.example.com -keyout "$W/up.key" -out "$W/up.crt" 2>/dev/null
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 5 -subj /CN=other \
  -keyout "$W/other.key" -out "$W/other.crt" 2>/dev/null
body() { python3 -c 'import json,sys; print(json.dumps({"certificate": open(sys.argv[1]).read(), "key": open(sys.argv[2]).read()}))' "$1" "$2"; }
check "a key of another certificate is refused" \
  "$(api -o /dev/null -w '%{http_code}' -X PUT -d "$(body "$W/up.crt" "$W/other.key")" $U/api/tls/upload)" 400
check "upload" "$(api -o /dev/null -w '%{http_code}' -X PUT -d "$(body "$W/up.crt" "$W/up.key")" $U/api/tls/upload)" 200
wait_until 90 "the VIP serves the uploaded certificate" '[ "$(served -fingerprint -sha256)" = "$(openssl x509 -noout -fingerprint -sha256 -in "$W/up.crt")" ]'
check "the key file stays root only" "$(vm 1 'stat -c %a /etc/k8s-appliance/tls/admin-ui-active.key')" 600

echo "=== ACME"
acme() { python3 - "$W/pebble-listener.pem" "$1" "${2:-https://127.0.0.1:14000/dir}" <<'P'
import json, sys
env = json.loads(sys.argv[2])
print(json.dumps({"domains": ["ui.example.com"], "server": sys.argv[3], "provider": "httpreq",
                  "ca_pem": open(sys.argv[1]).read(), "resolvers": ["127.0.0.1:8053"], "propagation_wait": 2,
                  **({"env": env} if env is not None else {})}))
P
}
check "a variable that loads a library is refused" \
  "$(api -o /dev/null -w '%{http_code}' -X PUT -d "$(acme '{"LD_PRELOAD": "/tmp/x.so"}')" $U/api/tls/acme)" 400
check "a variable read from a file is refused" \
  "$(api -o /dev/null -w '%{http_code}' -X PUT -d "$(acme '{"HTTPREQ_USERNAME_FILE": "/etc/shadow"}')" $U/api/tls/acme)" 400
check "save ACME settings" "$(api -o "$W/acme.json" -w '%{http_code}' -X PUT -d "$(acme '{"HTTPREQ_ENDPOINT": "http://127.0.0.1:8056"}')" $U/api/tls/acme)" 200
check "a renewal is pending" "$(field 'd["acme"]["pending"]' < "$W/acme.json")" True
check "the credential shows by name only" "$(tls | field 'd["acme"]["env_names"]')" "['HTTPREQ_ENDPOINT']"
check "no credential value in the status" "$(tls | grep -c 8056)" 0
check "no credential value in the activity" "$(su_sql 1 "select count(*) from audit_log where detail::text like '%8056%'")" 0
vm 1 'sudo systemctl start k8s-acme-renew'
check "the renewal run worked" "$(tls | field 'd["acme"]["last_ok"]')" True
check "the run took the request" "$(tls | field 'd["acme"]["pending"]')" False
check "the certificate names the domain" "$(tls | field 'd["domains"]')" "['ui.example.com']"
check "Pebble issued it" "$(tls | field '"Pebble" in d["issuer"]')" True
vm 1 'curl -s --cacert /opt/acmetest/cert.pem https://127.0.0.1:15000/roots/0' > "$W/root.pem"
wait_until 90 "the VIP serves the ACME certificate" \
  '[ "$(curl -s -o /dev/null -w %{http_code} --cacert "$W/root.pem" --resolve ui.example.com:8443:192.168.105.250 https://ui.example.com:8443/ui/)" = 200 ]'
first=$(served -fingerprint -sha256)

echo "=== renewal"
vm 1 'sudo systemctl start k8s-acme-renew'
check "a run without a request and inside 12 h does nothing" \
  "$(vm 1 'sudo journalctl -u k8s-acme-renew -n 3 -o cat' | grep -c 'acme_renew not due')" 1
check "renew now" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/tls/renew)" 202
vm 1 'sudo systemctl start k8s-acme-renew'
check "the forced renewal worked" "$(tls | field 'd["acme"]["last_ok"]')" True
wait_until 90 "the VIP serves the renewed certificate" '[ "$(served -fingerprint -sha256)" != "$first" ]'
check "settings saved without credentials keep them" \
  "$(api -o /dev/null -w '%{http_code}' -X PUT -d "$(acme null)" $U/api/tls/acme; tls | field 'd["acme"]["env_names"]')" "200['HTTPREQ_ENDPOINT']"

echo "=== a failed run"
# Pebble reuses the valid authorization of the account, so a dead DNS endpoint would not be called. A dead ACME
# directory fails every run.
check "save a dead ACME directory" "$(api -o /dev/null -w '%{http_code}' -X PUT -d "$(acme null https://127.0.0.1:9/dir)" $U/api/tls/acme)" 200
before=$(served -fingerprint -sha256)
vm 1 'sudo systemctl start k8s-acme-renew'
check "the run reports the failure" "$(tls | field 'd["acme"]["last_ok"]')" False
check "the served certificate stays" "$(sleep 35; served -fingerprint -sha256)" "$before"

echo "=== back to self-signed"
check "use self-signed" "$(api -o /dev/null -w '%{http_code}' -X PUT $U/api/tls/self-signed)" 200
self=$(vm 1 'sudo openssl x509 -noout -fingerprint -sha256 -in /etc/k8s-appliance/tls/admin-ui.crt')
wait_until 90 "the VIP serves the self-signed certificate" '[ "$(served -fingerprint -sha256)" = "$self" ]'
vm 1 'sudo systemctl start k8s-acme-renew'
check "a self-signed source runs no ACME" "$(vm 1 'sudo journalctl -u k8s-acme-renew -n 3 -o cat' | grep -c 'acme_renew not ACME')" 1

echo "=== headers and the backend sandbox (security review findings 8 and 9)"
check "HSTS for a year" "$(curl -sk -D - -o /dev/null $U/ui/ | tr -d '\r' | grep -i '^strict-transport-security:' | cut -d' ' -f2)" "max-age=31536000"
check "an error page names no nginx version" "$(curl -sk $U/inventory/x | grep -c 'nginx/[0-9]')" 0
for p in ProtectSystem=strict NoNewPrivileges=yes ProtectHome=yes PrivateTmp=yes; do
  check "the backend runs with $p" "$(vm 1 "systemctl show k8s-admin-backend -p ${p%%=*}")" "$p"
done

vm 1 'sudo systemctl stop acmetest-pebble acmetest-dns acmetest-shim; sudo rm -rf /opt/acmetest'
echo "=== acmetest done"
