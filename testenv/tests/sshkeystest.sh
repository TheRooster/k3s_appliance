#!/usr/bin/env bash
# SSH and disk tools on pre-config workers, step S1 (specs/preconfig-ssh-plan.md), on the Debian test cluster with one
# worker: the key table (migration 0020), the session routes /api/ssh-keys and the internal route /inventory/ssh-keys.
# SKIP_DEPLOY=1 skips the copy and the install run. Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" ${3:+-d "$3"} "$U$2"; }
jq_() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
ssh-keygen -q -t ed25519 -N '' -C 'one@test' -f "$TMP/one"
ssh-keygen -q -t ed25519 -N '' -C 'two@test' -f "$TMP/two"
ssh-keygen -q -t rsa -b 2048 -N '' -C 'small' -f "$TMP/small"
ssh-keygen -q -t rsa -b 3072 -N '' -C 'big' -f "$TMP/big"
ssh-keygen -q -t ecdsa -b 256 -N '' -C 'ec' -f "$TMP/ec"
body() { python3 -c "import json,sys; print(json.dumps({'label': sys.argv[1], 'key': open(sys.argv[2]).read()}))" "$1" "$2"; }
cleanup() { sql "delete from worker_ssh_keys" >/dev/null; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
check "admin1 re-run" "$(rerun 1)" changed=0
fi
check "migration head" "$(sql "select version_num from alembic_version")" "$MIG_HEAD"
check "no session, no list" "$(curl -sk -o /dev/null -w '%{http_code}' $U/api/ssh-keys)" 401
check "login" "$(login)" 200
cleanup

echo "=== add and list"
check "an ed25519 key" "$(call POST /api/ssh-keys "$(body alice "$TMP/one.pub")")" 201
check "the fingerprint is the one of ssh-keygen" "$(api $U/api/ssh-keys | jq_ "d['keys'][0]['fingerprint']")" "$(ssh-keygen -lf "$TMP/one.pub" | awk '{print $2}')"
check "the list holds label and type" "$(api $U/api/ssh-keys | jq_ "d['keys'][0]['label'] + ' ' + d['keys'][0]['type'] + ' ' + d['keys'][0]['created_by']")" "alice ssh-ed25519 admin"
check "the list does not hold the key" "$(api $U/api/ssh-keys | grep -c 'AAAA')" 0
check "the comment of the key line is dropped" "$(sql "select public_key like '%one@test%' from worker_ssh_keys")" f
check "an RSA key of 3072 bits" "$(call POST /api/ssh-keys "$(body bob@laptop "$TMP/big.pub")")" 201
check "an ECDSA key" "$(call POST /api/ssh-keys "$(body carol.ec "$TMP/ec.pub")")" 201

echo "=== refusals"
check "the same key under another label" "$(call POST /api/ssh-keys "$(body alice2 "$TMP/one.pub")")" 409
check "the same label with another key" "$(call POST /api/ssh-keys "$(body alice "$TMP/two.pub")")" 409
check "an RSA key of 2048 bits" "$(call POST /api/ssh-keys "$(body small "$TMP/small.pub")")" 400
printf 'command="id" %s' "$(cat "$TMP/two.pub")" > "$TMP/opt.pub"
check "a key with options" "$(call POST /api/ssh-keys "$(body opts "$TMP/opt.pub")")" 400
printf 'ssh-ed25519 notbase64!! x' > "$TMP/junk.pub"
check "junk" "$(call POST /api/ssh-keys "$(body junk "$TMP/junk.pub")")" 400
check "a bad label" "$(call POST /api/ssh-keys "$(body 'a b' "$TMP/two.pub")")" 400
check "no body" "$(call POST /api/ssh-keys '[]')" 400
check "nothing was stored by the refusals" "$(sql "select count(*) from worker_ssh_keys")" 3
sql "insert into worker_ssh_keys (label, public_key, fingerprint, created_by) select 'k' || g, 'ssh-ed25519 ' || g, 'x', 'test' from generate_series(1, 47) g" >/dev/null
check "50 keys are stored" "$(sql "select count(*) from worker_ssh_keys")" 50
check "the 51st is refused" "$(call POST /api/ssh-keys "$(body late "$TMP/two.pub")")" 409
sql "delete from worker_ssh_keys where label like 'k%'" >/dev/null

echo "=== the internal route"
# The internal nginx listens on the own internal address of each admin node, which is also the PXE server of the workers.
IA=$(vm 1 "ip -4 -o addr show | awk '/10\\.10\\.0\\./ {sub(\"/.*\", \"\", \$4); print \$4; exit}'")
check "an address with no lease gets 403" "$(vm 1 "curl -s -m 5 -o /dev/null -w '%{http_code}' http://$IA/inventory/ssh-keys")" 403
WORKER=$(vm 1 "sudo k3s kubectl get nodes --no-headers -l '!node-role.kubernetes.io/control-plane' -o custom-columns=N:.metadata.name | head -1")
[ -n "$WORKER" ] || { echo "FAIL no worker node"; exit 1; }
fetch() { # a pod on the worker, on the host network, so the request carries the address that Kea leased
  vm 1 "sudo k3s kubectl delete pod sshk --ignore-not-found >/dev/null; sudo k3s kubectl run sshk --image=busybox:1.36 --restart=Never --overrides='{\"spec\":{\"nodeName\":\"$WORKER\",\"hostNetwork\":true,\"restartPolicy\":\"Never\",\"containers\":[{\"name\":\"sshk\",\"image\":\"busybox:1.36\",\"command\":[\"sh\",\"-c\",\"wget -S -q -O - http://$IA/inventory/ssh-keys 2>&1\"]}]}}' >/dev/null"
  wait_until 90 "the pod ended" "[ \"\$(vm 1 'sudo k3s kubectl get pod sshk -o jsonpath={.status.phase}')\" = Succeeded ]" >/dev/null
  vm 1 "sudo k3s kubectl logs sshk; sudo k3s kubectl delete pod sshk >/dev/null"
}
OUT=$(fetch)
check "the worker gets 200" "$(echo "$OUT" | grep -c 'HTTP/1.1 200')" 1
check "the text is not cached" "$(echo "$OUT" | grep -ci 'Cache-Control: no-store')" 1
check "the text has 3 lines in label order" "$(echo "$OUT" | grep -cE '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256) AAAA')" 3
check "the first line is the key of alice with the label as comment" "$(echo "$OUT" | grep -c "^$(awk '{print $1" "$2}' "$TMP/one.pub") alice\$")" 1
check "no other comment is in the text" "$(echo "$OUT" | grep -c '@test')" 0

echo "=== pods and the internal network"
# A pod off the host network leaves the worker with the worker's address too. The boot script drops its new
# connections to the internal network, except the k3s API and the kubelets (security review finding 3).
podnet() {
  vm 1 "sudo k3s kubectl delete pod podnet --ignore-not-found >/dev/null; sudo k3s kubectl run podnet --image=busybox:1.36 --restart=Never --overrides='{\"spec\":{\"nodeName\":\"$WORKER\",\"restartPolicy\":\"Never\",\"containers\":[{\"name\":\"podnet\",\"image\":\"busybox:1.36\",\"command\":[\"sh\",\"-c\",\"wget -q -T 5 -O - http://$IA/ipxe/node?mac=$WMAC 2>&1 | grep -c bootstrap/; wget -q -T 5 -O - --no-check-certificate https://kubernetes.default.svc/version 2>&1 | grep -c 401; nslookup kubernetes.default.svc.cluster.local 2>&1 | grep -cw 10.43.0.1\"]}]}}' >/dev/null"
  wait_until 90 "the pod ended" "[ \"\$(vm 1 'sudo k3s kubectl get pod podnet -o jsonpath={.status.phase}')\" = Succeeded ]" >/dev/null
  vm 1 "sudo k3s kubectl logs podnet; sudo k3s kubectl delete pod podnet >/dev/null"
}
OUT=$(podnet)
check "a pod gets no boot script of its node" "$(echo "$OUT" | sed -n 1p)" 0
check "a pod reaches the k3s API" "$(echo "$OUT" | sed -n 2p)" 1
check "a pod resolves cluster names" "$(echo "$OUT" | sed -n 3p)" 1

echo "=== delete"
check "delete alice" "$(call DELETE /api/ssh-keys/alice)" 204
check "delete again" "$(call DELETE /api/ssh-keys/alice)" 404
check "2 keys are left" "$(api $U/api/ssh-keys | jq_ "len(d['keys'])")" 2
cleanup
check "none is left" "$(api $U/api/ssh-keys | jq_ "len(d['keys'])")" 0
check "the worker gets an empty text" "$(fetch | grep -c 'AAAA')" 0
echo "=== the admin and nodes pages"
# The keys panel moved to the admin page. The device ids are written by the pre-config form script.
check "the admin page has the keys panel and the form" "$(api $U/ui/admin/ | grep -cE 'id="(ssh-keys|key-form|key-text)"')" 3
check "the admin script uses the key routes" "$(api $U/ui/admin.js | grep -c '/api/ssh-keys' | awk '{ print ($1 >= 2) }')" 1
check "the nodes script shows the SSH command" "$(api $U/ui/nodes.js | grep -c 'ssh root@')" 1
check "the pre-config script names every kind of device id" "$(api $U/ui/preconfig.js | grep -cE 'partuuid:|"lv:"|"md:"' | awk '{ print ($1 >= 1) }')" 1
check "the nodes script shows the host key fingerprint" "$(api $U/ui/nodes.js | grep -c 'host_key')" 1
echo "=== SSHKEYSTEST END"
