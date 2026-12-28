#!/usr/bin/env bash
# Worker image upload (specs/worker-images-plan.md, step 5) on admin1: deploy, upload the Debian 13 image of the host architecture in
# 8 MB chunks, serve it, and check that a broken or unfinished upload can never be assigned. Stops at the first
# failure. Needs the image built by worker-images/recipes/debian13 in IMG (default testenv/.state/images/debian13-$HOST_ARCH).
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
export ARCH=${ARCH:-$HOST_ARCH}
sql() { su_sql 1 "$1"; }
IMG=${IMG:-$S/images/debian13-$HOST_ARCH}
NAME=uptest POOL=uppool CHUNK=$((8 * 1024 * 1024))
for f in vmlinuz initrd root.squashfs kernel-args; do [ -f "$IMG/$f" ] || { echo "FAIL no $IMG/$f"; exit 1; }; done
sum() { shasum -a 256 "$1" | cut -c1-64; }
size() { wc -c < "$1" | tr -d ' '; }
code() { api -o /dev/null -w '%{http_code}' "$@"; }
json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
# declare SHA_OF_INITRD: the create body, with the initrd sum given (a wrong one makes a broken upload)
declare_body() {
  python3 - "$IMG" "$1" <<'EOF'
import json, sys
img, initrd_sum = sys.argv[1], sys.argv[2]
import hashlib, os
def f(n, s=None):
    return {"name": n, "size": os.path.getsize(os.path.join(img, n)),
            "sha256": s or hashlib.sha256(open(os.path.join(img, n), "rb").read()).hexdigest()}
# Images built before R3 of specs/generic-worker-ops-plan.md name the root {root_url}.
args = open(os.path.join(img, "kernel-args")).read().strip().replace("{root_url}", "{url:root}")
print(json.dumps({"name": "uptest", "kernel_args": args,
                  "arches": {os.environ["ARCH"]: {"files": {"kernel": f("vmlinuz"), "initrd": f("initrd", initrd_sum or None),
                                         "root": f("root.squashfs")}}}}))
EOF
}
# upload ID ROLE FILE: send FILE in 8 MB chunks, print the last status
upload() {
  local id=$1 role=$2 file=$3 total off=0 st
  total=$(size "$file")
  while [ $off -lt "$total" ]; do
    st=$(dd if="$file" bs=$CHUNK skip=$((off / CHUNK)) count=1 2>/dev/null | curl -sk --max-time 120 -b $C -c $C \
      -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/octet-stream' --data-binary @- -X PUT \
      -o /dev/null -w '%{http_code}' "$U/api/images/$id/files/$ARCH/$role?offset=$off")
    [ "$st" = 200 ] || { echo "$st"; return; }
    off=$((off + CHUNK)); [ $off -gt "$total" ] && off=$total
  done
  echo 200
}
upload_all() { for r in "kernel vmlinuz" "initrd initrd" "root root.squashfs"; do set -- $r
  check "upload $1 of image $ID" "$(upload "$ID" "$1" "$IMG/$2")" 200; done; }

echo "=== deploy"
copy_repo 1
d=$(rerun 1); echo "admin1: $d"; [ -n "$d" ] || { echo "FAIL install run"; exit 1; }
check "audit_log table" "$(sql "select count(*) from information_schema.tables where table_name = 'audit_log'")" 1
check "images dir owner" "$(vm 1 'stat -c "%U %a" /srv/ipxe/images')" "k8s-backend 755"
check "staging dir owner" "$(vm 1 'stat -c "%U %a" /srv/ipxe/images/.staging')" "k8s-backend 700"
sql "update node_pools set image_id = null where name = '$POOL';
     delete from node_pools where name = '$POOL'; delete from worker_images where name = '$NAME'" >/dev/null
vm 1 "sudo rm -rf /srv/ipxe/images/$NAME"
# The SQL above skips the API, so the staging of earlier runs goes by hand. Only this test uploads on the test VM.
vm 1 "sudo find /srv/ipxe/images/.staging -mindepth 1 -maxdepth 1 -exec rm -rf {} +"
A0=$(sql "select coalesce(max(audit_id), 0) from audit_log")
check "login" "$(login)" 200
# A JSON body with a comma goes in a variable: bash 3.2 (macOS) brace-expands it inside "$(...)".
body="{\"name\": \"$POOL\"}"
check "create pool" "$(code -X POST -d "$body" $U/api/pools)" 201
DEFAULT=$(sql "select image_id from node_pools where name = 'kube'")
check "a new pool gets the default pool's image" "$(sql "select image_id from node_pools where name = '$POOL'")" "$DEFAULT"

echo "=== refusals before any upload"
body=$(declare_body '' | python3 -c 'import json,sys; b=json.load(sys.stdin); b["kernel_args"]="a=${x}"; print(json.dumps(b))')
check "kernel_args with \$" "$(api -X POST -d "$body" $U/api/images | json '["error"]')" "kernel_args may not hold \$, which iPXE expands"
check "no free space" "$(declare_body '' | python3 -c 'import json,sys; b=json.load(sys.stdin); list(b["arches"].values())[0]["files"]["root"]["size"]=2**50; print(json.dumps(b))' \
  | code -X POST -d @- $U/api/images)" 507
# Valid JSON padded to 100 KB: the pool exists afterwards only if the 64 KB limit is gone.
{ printf '{"name": "uppool2"}'; head -c 102400 /dev/zero | tr '\0' ' '; } > $S/big.json
check "100 KB body on another route" "$(code -X POST --data-binary @$S/big.json $U/api/pools)" 413
check "100 KB body not applied" "$(sql "select count(*) from node_pools where name = 'uppool2'")" 0

echo "=== good upload"
r=$(declare_body '' | api -X POST -d @- $U/api/images)
ID=$(echo "$r" | json '["id"]') || { echo "FAIL create: $r"; exit 1; }
GOOD=$ID; VER=$(echo "$r" | json '["version"]')
check "chunk at a wrong offset" "$(code -X PUT -H 'Content-Type: application/octet-stream' --data-binary x "$U/api/images/$ID/files/$ARCH/kernel?offset=5")" 409
check "chunk over 8 MB" "$(head -c $((CHUNK + 1)) /dev/zero | curl -sk -b $C -H 'Sec-Fetch-Site: same-origin' \
  -H 'Content-Type: application/octet-stream' --data-binary @- -X PUT -o /dev/null -w '%{http_code}' \
  "$U/api/images/$ID/files/$ARCH/root?offset=0")" 413
check "assign while uploading" "$(code -X PUT -d "{\"image_id\": $ID}" $U/api/pools/$POOL/image)" 409
check "staged file not served" "$(vm 1 "curl -s -o /dev/null -w '%{http_code}' http://10.10.0.2/ipxe/images/.staging/$ID/$ARCH/kernel")" 404
upload_all
check "finish" "$(code -X POST $U/api/images/$ID/finish)" 200
check "state" "$(sql "select state from worker_images where image_id = $ID")" ready
for f in vmlinuz initrd root.squashfs; do
  check "internal nginx serves $f" "$(vm 1 "curl -s http://10.10.0.2/ipxe/images/$NAME/$VER/$ARCH/$f | sha256sum" | cut -c1-64)" "$(sum "$IMG/$f")"
done
check "chunk to a ready image" "$(code -X PUT -H 'Content-Type: application/octet-stream' --data-binary x "$U/api/images/$ID/files/$ARCH/kernel?offset=0")" 409
check "staging emptied" "$(vm 1 "sudo test -e /srv/ipxe/images/.staging/$ID && echo left")" ""

echo "=== broken upload: wrong initrd sum"
r=$(declare_body 0000000000000000000000000000000000000000000000000000000000000000 | api -X POST -d @- $U/api/images)
ID=$(echo "$r" | json '["id"]') || { echo "FAIL create: $r"; exit 1; }
BAD=$ID; BADVER=$(echo "$r" | json '["version"]')
upload_all
check "finish refused" "$(code -X POST $U/api/images/$ID/finish)" 422
api -X POST $U/api/images/$ID/finish | json '["problems"]'
check "still uploading" "$(sql "select state from worker_images where image_id = $ID")" uploading
check "assign broken" "$(code -X PUT -d "{\"image_id\": $ID}" $U/api/pools/$POOL/image)" 409
check "broken not served" "$(vm 1 "curl -s -o /dev/null -w '%{http_code}' http://10.10.0.2/ipxe/images/$NAME/$BADVER/$ARCH/vmlinuz")" 404

echo "=== assign and delete"
check "assign good" "$(code -X PUT -d "{\"image_id\": $GOOD}" $U/api/pools/$POOL/image)" 200
check "pool image" "$(sql "select image_id from node_pools where name = '$POOL'")" "$GOOD"
check "delete assigned" "$(code -X DELETE $U/api/images/$GOOD)" 409
check "list shows the pool" "$(api $U/api/images | python3 -c "import json,sys; print([i['pools'] for i in json.load(sys.stdin)['images'] if i['id'] == $GOOD][0])")" "['$POOL']"
check "no image refused" "$(code -X PUT -d '{"image_id": null}' $U/api/pools/$POOL/image)" 400
check "back to the default image" "$(code -X PUT -d "{\"image_id\": $DEFAULT}" $U/api/pools/$POOL/image)" 200
check "delete broken" "$(code -X DELETE $U/api/images/$BAD)" 204
check "delete good" "$(code -X DELETE $U/api/images/$GOOD)" 204
check "files gone" "$(vm 1 "sudo ls -d /srv/ipxe/images/$NAME /srv/ipxe/images/.staging/$GOOD /srv/ipxe/images/.staging/$BAD 2>/dev/null")" ""
check "rows gone" "$(sql "select count(*) from worker_images where name = '$NAME'")" 0

echo "=== audit"
check "audit rows" "$(sql "select string_agg(action, ' ' order by audit_id) from audit_log where audit_id > $A0 and (object like 'image $NAME%' or object = 'pool $POOL')")" \
  "image_create image_finish image_create image_assign image_assign image_delete image_delete"
check "audit user" "$(sql "select distinct username from audit_log where audit_id > $A0 and object like 'image $NAME%'")" admin
code -X DELETE $U/api/pools/$POOL >/dev/null
echo "ALL PASS"
