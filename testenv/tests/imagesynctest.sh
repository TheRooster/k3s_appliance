#!/usr/bin/env bash
# Worker image replication (specs/worker-images-plan.md, step 6) on admin1 and a new admin2: the sync service,
# a newly joined admin node that pulls every version, the assign check, a failover of the internal VIP, and a
# delete. Needs admin1 installed. Wipes and joins admin2 (up to 45 min). Stops at the first failure.
# IMG is a recipe output directory for aarch64. Example: testenv/tests/imagesynctest.sh
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
sql() { su_sql 1 "$1"; }
IMG=${IMG:-$S/images/debian13-arm64} NAME=synctest CHUNK=$((8 * 1024 * 1024))
for f in vmlinuz initrd root.squashfs kernel-args; do [ -f "$IMG/$f" ] || { echo "FAIL no $IMG/$f"; exit 1; }; done
code() { api -o /dev/null -w '%{http_code}' "$@"; }
json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
sum() { shasum -a 256 "$1" | cut -c1-64; }
served() { vm "$1" "curl -s http://$2/ipxe/images/$NAME/$VER/aarch64/$3 | sha256sum" | cut -c1-64; }
upload() {
  local id=$1 role=$2 file=$3 total off=0 st
  total=$(wc -c < "$file" | tr -d ' ')
  while [ $off -lt "$total" ]; do
    st=$(dd if="$file" bs=$CHUNK skip=$((off / CHUNK)) count=1 2>/dev/null | curl -sk --max-time 120 -b $C -c $C \
      -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/octet-stream' --data-binary @- -X PUT \
      -o /dev/null -w '%{http_code}' "$U/api/images/$id/files/aarch64/$role?offset=$off")
    [ "$st" = 200 ] || { echo "$st"; return; }
    off=$((off + CHUNK)); [ $off -gt "$total" ] && off=$total
  done
  echo 200
}
copies() { sql "select string_agg(node_id, ',' order by node_id) from image_copies where image_id = $1"; }

echo "=== deploy on admin1"
copy_repo 1
d=$(rerun 1); echo "admin1: $d"; [ -n "$d" ] || { echo "FAIL install run"; exit 1; }
check "sync service" "$(vm 1 'systemctl is-active k8s-image-sync')" active
wait_until 120 "admin1 in image_hosts" "[ \"\$(sql \"select count(*) from image_hosts where node_id = 'admin1' and seen_at > now() - interval '2 minutes'\")\" = 1 ]"
wait_until 300 "admin1 holds every ready version" "[ \"\$(sql \"select count(*) from worker_images i where state = 'ready' and not exists (select 1 from image_copies c where c.image_id = i.image_id and c.node_id = 'admin1')\")\" = 0 ]"

echo "=== upload on admin1"
check "login" "$(login)" 200
sql "delete from worker_images where name = '$NAME'" >/dev/null
vm 1 "sudo rm -rf /srv/ipxe/images/$NAME"
body=$(python3 - "$IMG" <<'EOF'
import hashlib, json, os, sys
img = sys.argv[1]
def f(n):
    return {"name": n, "size": os.path.getsize(os.path.join(img, n)),
            "sha256": hashlib.sha256(open(os.path.join(img, n), "rb").read()).hexdigest()}
# Images built before R3 of specs/generic-worker-ops-plan.md name the root {root_url}.
args = open(os.path.join(img, "kernel-args")).read().strip().replace("{root_url}", "{url:root}")
print(json.dumps({"name": "synctest", "kernel_args": args,
                  "arches": {"aarch64": {"files": {"kernel": f("vmlinuz"), "initrd": f("initrd"),
                                                   "root": f("root.squashfs")}}}}))
EOF
)
r=$(api -X POST -d "$body" $U/api/images)
ID=$(echo "$r" | json '["id"]') || { echo "FAIL create: $r"; exit 1; }
VER=$(echo "$r" | json '["version"]')
for x in "kernel vmlinuz" "initrd initrd" "root root.squashfs"; do set -- $x
  check "upload $1" "$(upload "$ID" "$1" "$IMG/$2")" 200; done
check "finish" "$(code -X POST $U/api/images/$ID/finish)" 200
check "copy recorded at finish" "$(copies $ID)" admin1

echo "=== join admin2, which pulls every version"
wipe 2
check "admin2 joined" "$(join 2 1)" done
check "admin2 sync service" "$(vm 2 'systemctl is-active k8s-image-sync')" active
wait_until 600 "admin2 holds $NAME" "[ \"\$(copies $ID)\" = admin1,admin2 ]"
wait_until 300 "admin2 holds every ready version" "[ \"\$(sql \"select count(*) from worker_images i where state = 'ready' and not exists (select 1 from image_copies c where c.image_id = i.image_id and c.node_id = 'admin2')\")\" = 0 ]"
for f in vmlinuz initrd root.squashfs; do
  check "admin2 serves $f" "$(served 2 10.10.0.3 $f)" "$(sum "$IMG/$f")"
done
check "admin2 file mode" "$(vm 2 "stat -c %a /srv/ipxe/images/$NAME/$VER/aarch64/root.squashfs")" 644
check "admin2 staging empty" "$(vm 2 'sudo ls /srv/ipxe/images/.staging | grep -c sync-')" 0
A=$(sql "select max(version) from worker_images where name = 'alpine' and created_by = 'installer'")
check "admin2 serves built-in Alpine" "$(vm 2 "curl -s -o /dev/null -w '%{http_code}' http://10.10.0.3/ipxe/images/alpine/$A/aarch64/apkovl.tar.gz")" 200

echo "=== a pool gets a version only when every live admin node has it"
check "login" "$(login)" 200
code -X DELETE $U/api/pools/syncpool >/dev/null
check "create pool" "$(code -X POST -d '{"name": "syncpool"}' $U/api/pools)" 201
vm 2 'sudo systemctl stop k8s-image-sync'
sql "delete from image_copies where image_id = $ID and node_id = 'admin2'" >/dev/null
r=$(api -X PUT -d "{\"image_id\": $ID}" $U/api/pools/syncpool/image)
check "refused while admin2 lacks it" "$(echo "$r" | json '["lacking"]')" "['admin2']"
vm 2 'sudo systemctl start k8s-image-sync'
wait_until 300 "admin2 copy verified again" "[ \"\$(copies $ID)\" = admin1,admin2 ]"
check "assign" "$(code -X PUT -d "{\"image_id\": $ID}" $U/api/pools/syncpool/image)" 200

# The internal VIP follows the Patroni primary, which 2 nodes without quorum cannot move. A worker boots from the
# admin node whose Kea answered, at that node's own address, so admin2 serves the files without admin1.
echo "=== failover: admin1 down, admin2 serves the files at its own address"
kill_vm 1
wait_until 120 "admin2 holds the external VIP" "[ \"\$(vm 2 'ip -o -4 addr show' | grep -c ' 192.168.105.250/')\" = 1 ]"
for f in vmlinuz root.squashfs; do
  check "admin2 serves $f without admin1" "$(served 2 10.10.0.3 $f)" "$(sum "$IMG/$f")"
done
ADMIN=1 $T up | tail -1
wait_until 600 "admin1 back in the database" "[ \"\$(sql 'select 1')\" = 1 ]"
wait_until 300 "backend answers" "[ \"\$(login)\" = 200 ]"

echo "=== delete"
check "pool back to the default image" "$(code -X PUT -d "{\"image_id\": $(sql "select image_id from node_pools where name = 'kube'")}" $U/api/pools/syncpool/image)" 200
check "delete pool" "$(code -X DELETE $U/api/pools/syncpool)" 204
check "delete version" "$(code -X DELETE $U/api/images/$ID)" 204
check "copy rows gone" "$(sql "select count(*) from image_copies where image_id = $ID")" 0
echo "ALL PASS"
