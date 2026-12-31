#!/usr/bin/env bash
# Operator image join (specs/worker-images-plan.md, step 7) on admin1: upload an image, assign it to a pool, boot a
# worker with one blank disk into that pool, and check the join, the disk mount, the tmpfs data directory, a reboot
# and the deprovision. Stops at the first failure.
# IMG is a recipe's output directory, ARCH its architecture (aarch64 or x86_64), ROOT the name of its root file.
# IMG=builtin uploads nothing, and the pool keeps the default pool's image, built-in Alpine.
# Example: IMG=testenv/.state/images/rocky9-aarch64 testenv/tests/imagejointest.sh
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
IMG=${IMG:-$S/images/debian13-$HOST_ARCH}; export ARCH=${ARCH:-$HOST_ARCH}; ROOT=${ROOT:-root.squashfs}
NAME=jointest POOL=imgpool CHUNK=$((8 * 1024 * 1024))
MAC=52:54:00:00:05:01 W=3
[ "$IMG" = builtin ] || for f in vmlinuz initrd $ROOT kernel-args; do [ -f "$IMG/$f" ] || { echo "FAIL no $IMG/$f"; exit 1; }; done
code() { api -o /dev/null -w '%{http_code}' "$@"; }
json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
kc() { vm 1 "sudo k3s kubectl $*"; }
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

echo "=== deploy"
copy_repo 1
d=$(vm 1 "cd ~/repo && sudo $(install_env) bash installer/install.sh --non-interactive 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}')
echo "admin1: $d"; [ -n "$d" ] || { echo "FAIL install run"; exit 1; }
check "one template stored" "$(sql "select string_agg(app_version, ',') from config_templates where app_name = 'bootstrap-script'")" default
check "library files" "$(vm 1 'ls /opt/k8s-appliance/bootstrap' | tr '\n' ' ')" "common_ops.py openrc_ops.py systemd_ops.py "
ALPINE=$(sql "select image_id from worker_images where name = 'alpine' and created_by = 'installer' order by version desc limit 1")
check "built-in Alpine registered" "$([ -n "$ALPINE" ] && echo yes)" yes
check "default pool on built-in Alpine" "$(sql "select image_id from node_pools where name = 'kube'")" "$ALPINE"
check "no pool without an image" "$(sql "select count(*) from node_pools where image_id is null")" 0
check "Alpine manifest gone" "$(vm 1 'test -e /srv/ipxe/alpine/manifest.json && echo there || echo gone')" gone
offw; rm -f $S/worker$W-vars.fd $S/worker$W-data*.qcow2
# A failed run leaves its k3s node. A new node id means a new node password, so k3s refuses the same name again.
# It goes before the rows: node-sync takes the pool label off a node whose row is gone.
kc delete node -l node-restriction.kubernetes.io/appliance-pool=$POOL --ignore-not-found >/dev/null
sql "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac = '$MAC');
     delete from worker_nodes where current_mac = '$MAC';
     update node_pools set image_id = null where name = '$POOL'; delete from node_pools where name = '$POOL';
     delete from worker_images where name = '$NAME'" >/dev/null
vm 1 "sudo rm -rf /srv/ipxe/images/$NAME"

echo "=== upload and assign"
check "login" "$(login)" 200
if [ "$IMG" != builtin ]; then
r=$(python3 - "$IMG" "$ARCH" "$ROOT" "$NAME" <<'EOF' | api -X POST -d @- $U/api/images
import hashlib, json, os, sys
img, arch, root, name = sys.argv[1:]
def f(n):
    p = os.path.join(img, n)
    return {"name": n, "size": os.path.getsize(p), "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest()}
# Images built before R3 of specs/generic-worker-ops-plan.md name the root {root_url}.
args = open(os.path.join(img, "kernel-args")).read().strip().replace("{root_url}", "{url:root}")
print(json.dumps({"name": name, "kernel_args": args,
                  "arches": {arch: {"files": {"kernel": f("vmlinuz"), "initrd": f("initrd"), "root": f(root)}}}}))
EOF
)
ID=$(echo "$r" | json '["id"]') || { echo "FAIL create: $r"; exit 1; }
for x in "kernel vmlinuz" "initrd initrd" "root $ROOT"; do set -- $x
  check "upload $1" "$(upload "$ID" "$1" "$IMG/$2")" 200; done
check "finish" "$(code -X POST $U/api/images/$ID/finish)" 200
fi
body="{\"name\": \"$POOL\"}"
check "create pool" "$(code -X POST -d "$body" $U/api/pools)" 201
check "new pool on the default image" "$(sql "select image_id from node_pools where name = '$POOL'")" "$ALPINE"
check "pool list shows the image" "$(api $U/api/pools | python3 -c "import json,sys; print([p['image']['name'] for p in json.load(sys.stdin)['pools'] if p['name'] == '$POOL'][0])")" alpine
check "no OS column" "$(sql "select count(*) from information_schema.columns where table_name = 'node_pools' and column_name = 'os'")" 0
# A pool gets a version only when every live admin node holds a copy.
if [ "$IMG" != builtin ]; then
  N=$(sql "select count(*) from admin_nodes")
  wait_until 600 "every admin node holds the image" "[ \"\$(sql \"select count(*) from image_copies where image_id = $ID\")\" = $N ]"
fi
[ "$IMG" = builtin ] || check "assign" "$(code -X PUT -d "{\"image_id\": $ID}" $U/api/pools/$POOL/image)" 200

echo "=== discovery"
EFI=""; [ "$ARCH" = aarch64 ] && EFI=$S/ipxe-arm64.efi
WORKER=$W WORKER_ARCH=$ARCH WORKER_MAC=$MAC WORKER_EFI_APP=$EFI WORKER_DISK=1 WORKER_MEM=${WORKER_MEM:-4096} $T worker
wait_until 900 "node discovered" "[ -n \"\$(row node_id)\" ]"
NODE=$(row node_id)
wait_until 300 "disk reported" "[ \"\$(row \"(select count(*) from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'serial' = 'TESTDISK1')\")\" = 1 ]"

echo "=== pre-config with a mount, reboot, join"
body="{\"pool\": \"$POOL\", \"mounts\": [{\"disk\": \"serial:TESTDISK1\", \"mountpoint\": \"/data\", \"fstype\": \"ext4\"}]}"
check "pre-config" "$(code -X PUT -d "$body" $U/api/nodes/$NODE/pre-config)" 200
check "pre-config has no OS" "$(row "pre_config ? 'os'")" f
check "reboot" "$(code -X POST $U/api/nodes/$NODE/reboot)" 200
wait_until 1500 "worker Ready" "[ \"\$(row 'k8s_ready::text')\" = true ]"
check "status" "$(row status)" active
K8S=$(row label)
echo "os: $(kc get node $K8S -o jsonpath='{.status.nodeInfo.osImage}') kernel: $(kc get node $K8S -o jsonpath='{.status.nodeInfo.kernelVersion}')"
# node-sync sets the pool label, which the kubelet may not set, within one pass (30 s).
wait_until 90 "pool label" "[ \"\$(kc get node $K8S --no-headers -L node-restriction.kubernetes.io/appliance-pool | awk '{print \$NF}')\" = $POOL ]"

# A privileged pod enters the node's mount namespace and reports what the node sees.
probe() {
  kc delete pod imgprobe --ignore-not-found --wait >/dev/null
  sed "s/NODENAME/$K8S/" <<'EOF' | vm 1 'sudo k3s kubectl apply -f -' >/dev/null
apiVersion: v1
kind: Pod
metadata: {name: imgprobe, namespace: default}
spec:
  nodeName: NODENAME
  hostPID: true
  restartPolicy: Never
  tolerations: [{operator: Exists}]
  containers:
  - name: probe
    image: docker.io/library/busybox:1.37@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
    securityContext: {privileged: true}
    command: [nsenter, -t, "1", -m, -u, --, sh, -c, 'echo "data=$(awk "\$2 == \"/data\" {print \$3}" /proc/mounts) rancher=$(stat -f -c %T /var/lib/rancher) mem=$(awk "/MemAvailable/ {print int(\$2 / 1024)}" /proc/meminfo)MB dhcp=$(pgrep -x udhcpc >/dev/null && echo udhcpc || echo none) host=$(cat /proc/sys/kernel/hostname) selinux=$(cat /sys/fs/selinux/enforce 2>/dev/null || echo none) denied=$(dmesg | grep -c "avc:  denied")"']
EOF
  wait_until 300 "probe pod done" "[ \"\$(kc get pod imgprobe -o jsonpath='{.status.phase}')\" = Succeeded ]"
  kc logs imgprobe
}
P=$(probe); echo "probe: $P"
check "disk mounted" "$(echo "$P" | grep -o 'data=[a-z0-9]*')" data=ext4
check "data dir on tmpfs" "$(echo "$P" | grep -o 'rancher=[a-z0-9]*')" rancher=tmpfs
check "hostname" "$(echo "$P" | grep -o 'host=[a-z0-9-]*')" host=$K8S
# Alpine's initramfs DHCP client exits after the first lease, so a running udhcpc is what renews it.
[ "$IMG" = builtin ] && check "DHCP client keeps the lease" "$(echo "$P" | grep -o 'dhcp=[a-z]*')" dhcp=udhcpc
if [ "$(echo "$P" | grep -o 'selinux=[a-z0-9]*')" != selinux=none ]; then
  check "SELinux enforcing" "$(echo "$P" | grep -o 'selinux=[0-9]')" selinux=1
  check "no SELinux denials" "$(echo "$P" | grep -o 'denied=[0-9]*')" denied=0
fi

echo "=== reboot keeps the node and its disk"
B0=$(kc get node $K8S -o jsonpath='{.status.nodeInfo.bootID}')
echo system_reset | nc -U -w 2 $S/worker$W.mon >/dev/null
back() { local b; b=$(kc get node $K8S -o jsonpath='{.status.nodeInfo.bootID}')
  [ -n "$b" ] && [ "$b" != "$B0" ] && [ "$(kc get node $K8S --no-headers | awk '{print $2}')" = Ready ]; }
wait_until 1500 "node back with a new boot" back
P=$(probe); echo "probe: $P"
check "disk mounted after reboot" "$(echo "$P" | grep -o 'data=[a-z0-9]*')" data=ext4
kc delete pod imgprobe --wait >/dev/null

echo "=== reboot from the API: drain, reboot job, uncordon"
B0=$(kc get node $K8S -o jsonpath='{.status.nodeInfo.bootID}')
op=$(api -X POST $U/api/nodes/$NODE/reboot | json '["op_id"]') || { echo "FAIL reboot request"; exit 1; }
check "second reboot refused while one runs" "$(code -X POST $U/api/nodes/$NODE/reboot)" 409
wait_until 1200 "reboot finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
sql "select controller, message from node_ops where op_id = $op"
check "reboot done" "$(sql "select state from node_ops where op_id = $op")" done
check "new boot" "$(back && echo yes)" yes
check "uncordoned" "$(kc get node $K8S -o jsonpath='{.spec.unschedulable}')" ""
P=$(probe); echo "probe: $P"
check "disk mounted after the API reboot" "$(echo "$P" | grep -o 'data=[a-z0-9]*')" data=ext4
kc delete pod imgprobe --wait >/dev/null

echo "=== deprovision through the shared queue"
op=$(api -X POST $U/api/nodes/$NODE/deprovision | json '["op_id"]')
wait_until 900 "removal finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
sql "select controller, message from node_ops where op_id = $op"
check "removal done" "$(sql "select state from node_ops where op_id = $op")" done
check "row gone" "$(row 'count(*)')" 0
check "k3s node gone" "$(kc get node $K8S --no-headers --ignore-not-found | wc -l | tr -d ' ')" 0
offw
echo "ALL PASS"
