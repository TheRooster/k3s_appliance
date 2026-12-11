#!/usr/bin/env bash
# J1 acceptance: admin1 installed, admin2 running without an install. admin2 plays the joining node with curl.
set -u
cd /Users/jonathanroster/Projects/K8S_Appliance
T=testenv/testenv.sh; U=https://192.168.105.250:8443; C=/tmp/j1cookie
a1() { $T ssh "$@" 2>/dev/null; }
a2() { ADMIN=2 $T ssh "$@" 2>/dev/null; }
psql1() { a1 "sudo -u postgres psql -d kea -tAc \"$1\""; }
api() { curl -sk -b $C -c $C -H 'Content-Type: application/json' "$@"; }
# The first failed check ends the script with exit 1, so no later step waits on a broken state.
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }

RUNS0=$(a1 "sudo journalctl -u k8s-admin-join --no-pager | grep -c 'running site.yml'")
api -o /dev/null -d '{"username":"admin","password":"testpass123"}' $U/api/login
J=$(api -X POST $U/api/admin-nodes/join); echo "$J" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("issued", d["join_id"], d["address"]); print(d["command"][:120], "...")'
TOK=$(echo "$J" | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"].split("--token ")[1])')
PUB=$(echo "$J" | python3 -c 'import json,sys,re; print(re.search(r"--pubkey .(ssh-ed25519 \S+ \S+).", json.load(sys.stdin)["command"]).group(1))')
ID=$(echo "$J" | python3 -c 'import json,sys; print(json.load(sys.stdin)["join_id"])')

echo "--- external listener"
check "external POST /admin-join/request" "$(curl -sk -o /dev/null -w '%{http_code}' -X POST -d '{}' $U/admin-join/request)" 404
check "external GET /admin-join/status" "$(curl -sk -o /dev/null -w '%{http_code}' -H "X-Join-Token: $TOK" $U/admin-join/status)" 404

echo "--- joiner setup on admin2"
a2 "sudo ip addr replace 10.10.0.3/24 dev enp0s2; sudo ip link set enp0s2 up; sudo hostnamectl set-hostname admin2"
printf 'from="10.10.0.0/27" %s\n' "$(a1 'cat /etc/k8s-appliance/appliance_ssh_key.pub')" | a2 'sudo install -d -m 700 /root/.ssh; sudo tee /root/.ssh/authorized_keys >/dev/null' 
HK=$(a2 "cat /etc/ssh/ssh_host_ed25519_key.pub" | awk '{print $1" "$2}')
req() { a2 "curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d '{\"token\":\"$1\",\"hostname\":\"admin2\",\"address\":\"10.10.0.3\",\"internal_iface\":\"enp0s2\",\"ssh_host_key\":\"$2\",\"os\":\"debian 12\"}' http://10.10.0.2/admin-join/request"; }
FAKEKEY="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"

echo "--- refusals"
check "wrong token" "$(req wrongtoken0000000000000000000000000000000 "$HK")" 403
check "wrong token left no request" "$(psql1 "select state from admin_join_tokens where join_id=$ID")" issued
J2=$(api -X POST $U/api/admin-nodes/join); TOK2=$(echo "$J2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"].split("--token ")[1])'); ID2=$(echo "$J2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["join_id"])')
check "second join gets the next address" "$(echo "$J2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["address"])')" 10.10.0.4
psql1 "update admin_join_tokens set expires_at = now() - interval '1 minute' where join_id=$ID2" >/dev/null
check "expired token" "$(req "$TOK2" "$HK")" 403
check "expired token left no request" "$(psql1 "select state from admin_join_tokens where join_id=$ID2")" issued
psql1 "update admin_join_tokens set state='done', expires_at = now() + interval '10 minutes' where join_id=$ID2" >/dev/null
check "used token" "$(req "$TOK2" "$HK")" 403

echo "--- request, binding, confirmation"
check "valid request" "$(req "$TOK" "$HK")" 202
check "same token, other host key" "$(req "$TOK" "$FAKEKEY")" 403
check "binding kept the first host key" "$(psql1 "select ssh_host_key from admin_join_tokens where join_id=$ID")" "$HK"
check "status from joiner" "$(a2 "curl -s -H 'X-Join-Token: $TOK' http://10.10.0.2/admin-join/status" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')" requested
echo "waiting 40 s (one poll interval) before confirming"
sleep 40
check "no push before confirm" "$(psql1 "select state from admin_join_tokens where join_id=$ID")" requested
check "no run in service log" "$(a1 "sudo journalctl -u k8s-admin-join --no-pager | grep -c 'running site.yml'")" "$RUNS0"
check "confirm" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$ID/confirm)" 200
check "second confirm refused" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$ID/confirm)" 409
for _ in $(seq 60); do s=$(psql1 "select state from admin_join_tokens where join_id=$ID"); [ "$s" = running ] || [ "$s" = confirmed ] || break; sleep 10; done
echo "final state: $s"
psql1 "select message from admin_join_tokens where join_id=$ID"
a1 "sudo journalctl -u k8s-admin-join --no-pager | tail -4"
a1 "sudo grep -E 'PLAY RECAP' -A3 /var/log/k8s-admin-join/join-$ID.log"
echo DONE
