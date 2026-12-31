#!/usr/bin/env bash
# Worker image life cycle (specs/worker-images-plan.md, step 9) on 3 admin nodes: upload 2 versions, assign version 1
# to a pool, boot a worker of ARCH into it, move the pool to version 2 and reboot the worker from the API, roll back to
# version 1, then power off the admin node that holds the internal VIP and power cycle the worker. Joins admin2 and
# admin3 when they are not admin nodes yet (up to 45 min each). Needs admin1 installed. Stops at the first failure.
# IMG is a recipe output directory for ARCH (default the host architecture). Example: testenv/tests/imagetest.sh
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
export ARCH=${ARCH:-$HOST_ARCH}
VIA=1   # the admin node the test reaches the database and k3s through; it moves during the failover
sql() { su_sql $VIA "$1"; }
kc() { vm $VIA "sudo k3s kubectl $*"; }
IMG=${IMG:-$S/images/debian13-$HOST_ARCH} NAME=imagetest POOL=imagepool CHUNK=$((8 * 1024 * 1024))
MAC=52:54:00:00:06:01 W=4
for f in vmlinuz initrd root.squashfs kernel-args; do [ -f "$IMG/$f" ] || { echo "FAIL no $IMG/$f"; exit 1; }; done
code() { api -o /dev/null -w '%{http_code}' "$@"; }
json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
offw() { echo quit | nc -U -w 2 $S/worker$W.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker$W.pid; }
upload() {
  local id=$1 role=$2 file=$3 total off=0 st
  total=$(wc -c < "$file" | tr -d ' ')
  while [ $off -lt "$total" ]; do
    st=$(dd if="$file" bs=$CHUNK skip=$((off / CHUNK)) count=1 2>/dev/null | curl -sk --max-time 120 -b $C -c $C \
      -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/octet-stream' --data-binary @- -X PUT \
      -o /dev/null -w '%{http_code}' "$U/api/images/$id/files/$ARCH/$role?offset=$off")
    [ "$st" = 200 ] || { echo "$st"; return; }
    off=$((off + CHUNK)); [ $off -gt "$total" ] && off=$total
  done
  echo 200
}
# version TAG: upload the image as the next version of $NAME, with imagetest=TAG added to its kernel arguments so
# /proc/cmdline on the worker names the version it booted. Prints the image id.
version() {
  local r id
  r=$(python3 - "$IMG" "$NAME" "$1" <<'EOF' | api -X POST -d @- $U/api/images
import hashlib, json, os, sys
img, name, tag = sys.argv[1:]
def f(n):
    p = os.path.join(img, n)
    return {"name": n, "size": os.path.getsize(p), "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest()}
args = open(os.path.join(img, "kernel-args")).read().strip() + " imagetest=" + tag
print(json.dumps({"name": name, "kernel_args": args,
                  "arches": {os.environ["ARCH"]: {"files": {"kernel": f("vmlinuz"), "initrd": f("initrd"), "root": f("root.squashfs")}}}}))
EOF
)
  id=$(echo "$r" | json '["id"]') || { echo "FAIL create: $r" >&2; exit 1; }
  for x in "kernel vmlinuz" "initrd initrd" "root root.squashfs"; do set -- $x
    check "upload $1" "$(upload "$id" "$1" "$IMG/$2")" 200 >&2; done
  check "finish" "$(code -X POST $U/api/images/$id/finish)" 200 >&2
  echo "$id"
}
copies() { sql "select string_agg(node_id, ',' order by node_id) from image_copies where image_id = $1"; }
# The kernel command line is the same in every container, so an unprivileged pod on the node can read it.
cmdline() {
  kc delete pod imgcmd --ignore-not-found --wait >/dev/null
  sed "s/NODENAME/$K8S/" <<'EOF' | vm $VIA 'sudo k3s kubectl apply -f -' >/dev/null
apiVersion: v1
kind: Pod
metadata: {name: imgcmd, namespace: default}
spec:
  nodeName: NODENAME
  restartPolicy: Never
  tolerations: [{operator: Exists}]
  containers:
  - name: cmd
    image: docker.io/library/busybox:1.37@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
    command: [cat, /proc/cmdline]
EOF
  wait_until 300 "cmdline pod done" "[ \"\$(kc get pod imgcmd -o jsonpath='{.status.phase}')\" = Succeeded ]" >&2
  kc logs imgcmd; kc delete pod imgcmd --wait >/dev/null
}
booted() { cmdline | grep -o 'imagetest=[0-9]*'; }
boot_id() { kc get node $K8S -o jsonpath='{.status.nodeInfo.bootID}'; }
back() { local b; b=$(boot_id); [ -n "$b" ] && [ "$b" != "$B0" ] && [ "$(kc get node $K8S --no-headers | awk '{print $2}')" = Ready ]; }
needs_reboot() { api $U/api/nodes | python3 -c "import json,sys; print([n['needs_reboot'] for n in json.load(sys.stdin)['nodes'] if n['node_id'] == '$NODE'][0])"; }
# api_reboot: reboot the worker from the API (drain, reboot job, uncordon) and wait for the new boot.
api_reboot() {
  B0=$(boot_id)
  local op; op=$(api -X POST $U/api/nodes/$NODE/reboot | json '["op_id"]') || { echo "FAIL reboot request"; exit 1; }
  wait_until 1200 "reboot finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
  check "reboot done" "$(sql "select state from node_ops where op_id = $op")" done
  wait_until 300 "node back with a new boot" back
}
vip_holder() { local n; for n in 1 2 3; do
  [ -f "$(pidf $n)" ] && [ "$(vm $n 'ip -o -4 addr show' | grep -c ' 10.10.0.1/')" = 1 ] && { echo $n; return; }; done; }

echo "=== 3 admin nodes"
copy_repo 1
d=$(vm 1 "cd ~/repo && sudo $(install_env) bash installer/install.sh --non-interactive 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}')
echo "admin1: $d"; [ -n "$d" ] || { echo "FAIL install run"; exit 1; }
for n in 2 3; do
  if [ "$(sql "select count(*) from admin_nodes where node_id = 'admin$n'")" = 1 ]; then echo "admin$n already joined"
  else wipe $n; check "admin$n joined" "$(join $n 1)" done; fi
done
whole 1 3
check "login" "$(login)" 200

echo "=== clean up an earlier run"
offw; rm -f $S/worker$W-vars.fd
kc delete node -l node-restriction.kubernetes.io/appliance-pool=$POOL --ignore-not-found >/dev/null
sql "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac = '$MAC');
     delete from worker_nodes where current_mac = '$MAC'" >/dev/null
code -X DELETE $U/api/pools/$POOL >/dev/null
for id in $(sql "select image_id from worker_images where name = '$NAME'"); do code -X DELETE $U/api/images/$id >/dev/null; done
check "no $NAME versions left" "$(sql "select count(*) from worker_images where name = '$NAME'")" 0

echo "=== upload 2 versions, every admin node copies them"
V1=$(version 1) || exit 1
V2=$(version 2) || exit 1
check "version numbers" "$(sql "select string_agg(version::text, ',' order by version) from worker_images where name = '$NAME'")" 1,2
wait_until 900 "every admin node holds version 1" "[ \"\$(copies $V1)\" = admin1,admin2,admin3 ]"
wait_until 900 "every admin node holds version 2" "[ \"\$(copies $V2)\" = admin1,admin2,admin3 ]"

echo "=== assign version 1, boot a worker into the pool"
check "create pool" "$(code -X POST -d "{\"name\": \"$POOL\"}" $U/api/pools)" 201
check "assign version 1" "$(code -X PUT -d "{\"image_id\": $V1}" $U/api/pools/$POOL/image)" 200
WORKER=$W WORKER_ARCH=$ARCH WORKER_MAC=$MAC WORKER_MEM=${WORKER_MEM:-2048} $T worker
wait_until 900 "node discovered" "[ -n \"\$(row node_id)\" ]"
NODE=$(row node_id)
# macOS bash 3.2 brace-expands a JSON body with a comma inside "$(...)", so the body goes in a variable first.
body="{\"pool\": \"$POOL\", \"mounts\": []}"
IP0=$(row "hw_facts ->> 'ip'")
check "pre-config" "$(code -X PUT -d "$body" $U/api/nodes/$NODE/pre-config)" 200
check "the discovery address is reserved" "$(reserved $MAC)" "$IP0"
check "reboot into the pool" "$(code -X POST $U/api/nodes/$NODE/reboot)" 200
wait_until 1500 "worker Ready" "[ \"\$(row 'k8s_ready::text')\" = true ]"
check "the worker runs at its reserved address" "$(node_ip $NODE)" "$IP0"
K8S=$(row label)
check "booted version 1" "$(row boot_image_id)" "$V1"
check "kernel command line of version 1" "$(booted)" imagetest=1
check "no reboot needed" "$(needs_reboot)" False

echo "=== move the pool to version 2, reboot from the API"
check "assign version 2" "$(code -X PUT -d "{\"image_id\": $V2}" $U/api/pools/$POOL/image)" 200
check "node needs a reboot" "$(needs_reboot)" True
check "pool counts 1 node to reboot" "$(api $U/api/pools | python3 -c "import json,sys; print([p['needs_reboot'] for p in json.load(sys.stdin)['pools'] if p['name'] == '$POOL'][0])")" 1
check "version 2 in use, delete refused" "$(code -X DELETE $U/api/images/$V2)" 409
api_reboot
check "booted version 2" "$(row boot_image_id)" "$V2"
check "kernel command line of version 2" "$(booted)" imagetest=2
check "reboot no longer needed" "$(needs_reboot)" False

echo "=== roll back to version 1"
check "assign version 1 again" "$(code -X PUT -d "{\"image_id\": $V1}" $U/api/pools/$POOL/image)" 200
check "node needs a reboot" "$(needs_reboot)" True
api_reboot
check "booted version 1 again" "$(row boot_image_id)" "$V1"
check "kernel command line of version 1" "$(booted)" imagetest=1

echo "=== failover: power off the internal VIP holder, power cycle the worker"
H=$(vip_holder); [ -n "$H" ] || { echo "FAIL no admin node holds 10.10.0.1"; exit 1; }
VIA=$(( H % 3 + 1 )); HIP=$(ip_of $H $VIA)
echo "admin$H ($HIP) holds the internal VIP; the test goes through admin$VIA"
kill_vm $H
wait_until 300 "internal VIP moved" "h=\$(vip_holder); [ -n \"\$h\" ] && [ \"\$h\" != $H ]"
wait_until 300 "database answers" "[ \"\$(sql 'select 1')\" = 1 ]"
wait_until 300 "backend answers" "[ \"\$(login)\" = 200 ]"
# The failover checks of the old failtest.sh: a survivor leads Patroni, etcd keeps quorum, the database takes writes.
leader=$(vm $VIA 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m["Member"] for m in json.load(sys.stdin) if m["Role"]=="Leader"][0])')
check "Patroni leader is a survivor" "$([ -n "$leader" ] && [ "$leader" != admin$H ] && echo yes)" yes
# Right after the power off, a survivor's etcd can still be electing a leader.
wait_until 120 "etcd quorum, 2 of 3 healthy" "[ \"\$(vm $VIA \"$E --endpoints https://$(ip_of $VIA $VIA):2379 endpoint health --cluster 2>&1\" | grep -c 'is healthy')\" = 2 ]"
check "database writable through the VIP" "$(vm $VIA 'sudo bash -c ". /etc/k8s-appliance/backend.env; psql -w \"\$ADMIN_DSN\" -tAc \"select pg_is_in_recovery()\""')" f
B0=$(boot_id)
echo system_reset | nc -U -w 2 $S/worker$W.mon >/dev/null
wait_until 1500 "worker back with a new boot" back
C1=$(cmdline)
check "kernel command line of version 1" "$(echo "$C1" | grep -o 'imagetest=[0-9]*')" imagetest=1
check "files from a survivor" "$(echo "$C1" | grep -c "//$HIP/")" 0
echo "served by $(echo "$C1" | grep -o 'http://[0-9.]*' | head -1)"
check "booted version 1 through the failover" "$(row boot_image_id)" "$V1"
# The new boot shows before k3s marks the worker Ready, and k8s-node-sync copies that every 30 s.
wait_until 600 "worker Ready" "[ \"\$(row 'k8s_ready::text')\" = true ]"

echo "=== admin$H back"
ADMIN=$H ADMIN_MEM=$([ $H = 1 ] && echo 4096 || echo 3072) $T up | tail -1
wait_until 900 "3 etcd members healthy" "[ \"\$(vm $VIA \"$E --endpoints https://\$(ip_of $VIA $VIA):2379 endpoint health --cluster 2>&1\" | grep -c 'is healthy')\" = 3 ]"
wait_until 900 "3 Patroni members running" "[ \"\$(vm $VIA 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin) if m[\"State\"] in (\"running\", \"streaming\")))')\" = 3 ]"
wait_until 600 "admin$H k3s Ready" "[ \"\$(kc get node admin$H --no-headers | awk '{print \$2}')\" = Ready ]"
wait_until 600 "admin$H streams as a replica" "echo \"\$(vm $H 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print([m[\"Role\"] + \" \" + m[\"State\"] for m in json.load(sys.stdin) if m[\"Member\"] == \"admin$H\"][0])')\" | grep -Eq '^(Replica|Sync Standby) (running|streaming)$'"
rerun_all

echo "=== clean up"
check "login" "$(login)" 200
op=$(api -X POST $U/api/nodes/$NODE/deprovision | json '["op_id"]')
wait_until 900 "removal finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
check "removal done" "$(sql "select state from node_ops where op_id = $op")" done
check "the reservation is gone" "$(reserved $MAC)" ""
offw
check "delete version 2" "$(code -X DELETE $U/api/images/$V2)" 204
check "pool back to the default image" "$(code -X PUT -d "{\"image_id\": $(sql "select image_id from node_pools where name = 'kube'")}" $U/api/pools/$POOL/image)" 200
check "delete pool" "$(code -X DELETE $U/api/pools/$POOL)" 204
check "delete version 1" "$(code -X DELETE $U/api/images/$V1)" 204
echo "ALL PASS"
