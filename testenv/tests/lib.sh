# shellcheck shell=bash
# Shared setup of the test scripts. Source it: . "$(dirname "$0")/lib.sh"
# It changes to the repository root and needs TEST_ADMIN_PASSWORD, the admin UI password of the test cluster.
: "${TEST_ADMIN_PASSWORD:?set TEST_ADMIN_PASSWORD to the admin password of the test cluster}"
export TEST_ADMIN_PASSWORD
# No brace expansion: macOS bash 3.2 expands a JSON body such as {"a": 1, "b": 2} inside "$(...)" into 2 words,
# and check then compares the wrong ones.
set +B
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit 1
. testenv/host.sh
D=testenv/tests
T=testenv/testenv.sh; S=testenv/.state; U=https://192.168.105.250:8443; C=${C:-/tmp/testcookie}
# Every install run passes the same Alpine settings, so a re-run changes nothing. Both consoles: Linux uses the last
# one that exists, ttyS0 on x86_64 and ttyAMA0 on aarch64.
install_env() { echo "ALPINE_FLAVOR=${ALPINE_FLAVOR:-virt} ALPINE_KERNEL_ARGS='console=ttyS0 console=ttyAMA0'"; }
# The worker that suite.sh stage 5 joins, and the iPXE name of the host architecture for /ipxe/node?arch=.
WMAC=52:54:00:00:03:01
# The newest migration in the repository, the schema version every deployed node must report.
MIG_HEAD=$(for f in migrations/versions/[0-9]*_*.py; do f=${f##*/}; echo "${f%%_*}"; done | sort | tail -1)
IPXE_ARCH=$([ "$HOST_ARCH" = aarch64 ] && echo arm64 || echo x86_64)
vm() { ADMIN=$1 $T ssh "${@:2}" 2>/dev/null; }
check() { if [ "$2" = "$3" ]; then echo "PASS $1 ($2)"; else echo "FAIL $1: got '$2', want '$3'"; exit 1; fi; }
wait_until() { local n=$1 d=$2; shift 2; local end=$((SECONDS + n))
  until eval "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || { echo "FAIL timeout: $d"; exit 1; }; sleep 10; done
  echo "PASS $d ($((n - end + SECONDS)) s)"; }
su_sql() { printf '%s\n' "$2" | vm "$1" "sudo bash -c 'PGPASSWORD=\$(cat /etc/k8s-appliance/secrets/patroni_superuser_password) psql -w -tA -h 10.10.0.1 -U postgres -d kea'"; }
api() { curl -sk --max-time 20 -b $C -c $C -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/json' "$@"; }
login() { api -o /dev/null -w '%{http_code}' -d "{\"username\":\"admin\",\"password\":\"$TEST_ADMIN_PASSWORD\"}" $U/api/login; }
rerun() { vm "$1" "cd ~/repo && sudo $(install_env) bash installer/install.sh --non-interactive 2>&1 | grep -o 'changed=[0-9]*  *unreachable=0  *failed=0'" | awk '{print $1}'; }
copy_repo() { COPYFILE_DISABLE=1 tar --exclude testenv --exclude .git --exclude .claude --exclude .DS_Store --exclude __pycache__ -czf - . \
  | vm "$1" 'sudo rm -rf ~/repo; mkdir ~/repo && tar -xzf - -C ~/repo'; }
E='sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt --key /etc/etcd/pki/server.key'
ip_of() { su_sql "$2" "select host(internal_ip) from admin_nodes where node_id = 'admin$1'"; }
pidf() { [ "$1" = 1 ] && echo $S/admin.pid || echo $S/admin$1.pid; }
name() { [ "$1" = 1 ] && echo admin || echo admin$1; }
# kill N: hard power off, as a dead node.
kill_vm() { echo quit | nc -U -w 2 $S/$(name $1).mon >/dev/null 2>&1; sleep 3; rm -f $(pidf $1); }
# off_admin N: hard power off and delete the root disk and firmware variables, for a node the test is done with.
off_admin() { kill_vm $1; rm -f $S/$(name $1).qcow2 $S/$(name $1)-vars.fd $S/$(name $1).log; }
wipe() { off_admin $1; ADMIN=$1 ADMIN_MEM=3072 $T up | tail -1; copy_repo $1; }
# join N VIA: issue a join on the external VIP, run the wrapper on admin N, confirm, print the final state.
join() {
  su_sql $2 "update admin_join_tokens set expires_at = now() - interval '1 minute' where state <> 'done'" >/dev/null
  check "login" "$(login)" 200 >&2
  local cmd id st end=$((SECONDS + 2700))
  cmd=$(api -X POST $U/api/admin-nodes/join | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"])')
  id=$(su_sql $2 "select max(join_id) from admin_join_tokens")
  printf '%s\n' "cd /home/admin/repo && $cmd > /tmp/join.out 2>&1" | vm $1 'cat > /tmp/join-cmd.sh'
  vm $1 'sudo rm -f /tmp/join.out; sudo systemctl reset-failed join-test 2>/dev/null; sudo systemd-run --quiet --unit join-test --collect bash /tmp/join-cmd.sh'
  wait_until 120 "admin$1 request recorded" "[ \"\$(su_sql $2 'select state from admin_join_tokens where join_id = $id')\" = requested ]" >&2
  check "confirm admin$1" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/admin-nodes/join/$id/confirm)" 200 >&2
  until st=$(su_sql $2 "select state from admin_join_tokens where join_id = $id"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: join" >&2; exit 1; }; sleep 15
  done
  su_sql $2 "select message from admin_join_tokens where join_id = $id" | head -6 >&2
  echo "$st"
}
# remove NODE BODY VIA: request a removal on the external VIP, wait, print the final state.
remove() {
  check "login" "$(login)" 200 >&2
  local r op st end=$((SECONDS + 2700))
  r=$(api -X POST -d "$2" $U/api/admin-nodes/$1/remove)
  op=$(echo "$r" | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])') || { echo "FAIL request: $r" >&2; exit 1; }
  until st=$(su_sql $3 "select state from node_ops where op_id = $op"); [ "$st" = done ] || [ "$st" = failed ]; do
    [ $SECONDS -lt $end ] || { echo "FAIL timeout: op $op" >&2; exit 1; }; sleep 15
  done
  su_sql $3 "select message from node_ops where op_id = $op" | head -6 >&2
  echo "$st"
}
force() { remove admin$1 "{\"force\": true, \"confirm\": \"admin$1 is powered off\"}" $2; }
members() { vm $1 "$E --endpoints https://$(ip_of $1 $1):2379 member list"; }
# gone N VIA: admin N is out of every member list and table.
gone() {
  check "admin$1 not in admin_nodes" "$(su_sql $2 "select count(*) from admin_nodes where node_id = 'admin$1'")" 0
  check "admin$1 not in etcd" "$(members $2 | grep -c ", admin$1,")" 0
  wait_until 120 "admin$1 not in Patroni" "[ \"\$(vm $2 'sudo patronictl -c /etc/patroni/config.yml list -f json' | grep -c '\"admin$1\"')\" = 0 ]"
  check "admin$1 not in k3s" "$(vm $2 "sudo k3s kubectl get node admin$1 --no-headers --ignore-not-found" | wc -l | tr -d ' ')" 0
  check "no per-node rows for admin$1" "$(su_sql $2 "select (select count(*) from config_data where scope = 'admin$1') + (select count(*) from config_apply_status where node_id = 'admin$1')")" 0
}
# whole VIA COUNT: every member list has COUNT entries and every etcd member is healthy.
whole() {
  check "$2 voting etcd members" "$(members $1 | grep -c ', false$')" $2
  check "$2 etcd members healthy" "$(vm $1 "$E --endpoints https://$(ip_of $1 $1):2379 endpoint health --cluster 2>&1" | grep -c 'is healthy')" $2
  wait_until 300 "$2 Patroni members running" "[ \"\$(vm $1 'sudo patronictl -c /etc/patroni/config.yml list -f json' | python3 -c 'import json,sys; print(sum(1 for m in json.load(sys.stdin) if m[\"State\"] in (\"running\", \"streaming\")))')\" = $2 ]"
  wait_until 300 "$2 k3s nodes Ready" "[ \"\$(vm $1 'sudo k3s kubectl get nodes -l node-role.kubernetes.io/control-plane --no-headers' | awk '\$2 == \"Ready\"' | wc -l | tr -d ' ')\" = $2 ]"
  check "$2 admin_nodes rows" "$(su_sql $1 'select count(*) from admin_nodes')" $2
}


# --- Helpers for the suite (specs/test-suite-plan.md) ---

# needs ARCH...: exit 77 (a skip for suite.sh) when the host cannot run a VM of ARCH without EMULATE=1.
needs() { local a; for a in "$@"; do
  [ "$a" = "$HOST_ARCH" ] || [ "${EMULATE:-0}" = 1 ] || { echo "SKIP needs an $a VM on this $HOST_ARCH host (set EMULATE=1)"; exit 77; }
done; }
# admins: the numbers of the running admin VMs.
admins() { local n; for n in 1 2 3 4 5 6 7 8 9; do [ -f "$(pidf $n)" ] && kill -0 "$(cat "$(pidf $n)")" 2>/dev/null && echo $n; done; return 0; }
# deploy: copy the repo to every running admin VM and re-run install.sh there. suite.sh deploys once per stage and
# sets SKIP_DEPLOY=1 for the tests inside it.
deploy() {
  [ -n "${SKIP_DEPLOY:-}" ] && return 0
  local n d
  for n in $(admins); do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
}
# rerun_nodes N...: admin N... re-run install.sh at the same time, and each changes nothing.
rerun_nodes() {
  local n d; d=$(mktemp -d)
  for n in "$@"; do rerun "$n" > "$d/$n" & done
  wait
  for n in "$@"; do check "admin$n re-run" "$(cat "$d/$n")" changed=0; done
  rm -rf "$d"
}
# rerun_all: every running admin node re-runs install.sh and changes nothing.
rerun_all() { rerun_nodes $(admins); }
code() { api -o /dev/null -w '%{http_code}' "$@"; }
json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
sha() { sha_sum 256 "$1"; }

# boot_worker W MAC [DISKS]: start worker W of the host architecture (WORKER_ARCH overrides) with MAC and DISKS blank
# data disks. An aarch64 worker starts the admin node's arm64 iPXE binary from a FAT disk.
boot_worker() {
  local arch="${WORKER_ARCH:-$HOST_ARCH}"
  if [ "$arch" = aarch64 ] && [ ! -f $S/ipxe-arm64.efi ]; then
    vm 1 'sudo cat /var/lib/k8s-appliance/ipxe/ipxe-arm64.efi' > $S/ipxe-arm64.efi
    [ -s $S/ipxe-arm64.efi ] || { rm -f $S/ipxe-arm64.efi; echo "FAIL no arm64 iPXE binary on admin1"; exit 1; }
  fi
  WORKER=$1 WORKER_ARCH=$arch WORKER_MAC=$2 WORKER_DISK=${3:-} $T worker || { echo "FAIL start worker$1"; exit 1; }
}
# off_worker W: power off worker W, as a pulled plug.
off_worker() { local w=${1:-}; echo quit | nc -U -w 2 $S/worker$w.mon >/dev/null 2>&1; sleep 3; rm -f $S/worker$w.pid; }
# wipe_worker W MAC: power off worker W and delete its disks, firmware variables and database rows.
wipe_worker() {
  off_worker "$1"; rm -rf $S/worker$1-vars.fd $S/worker$1-x86-vars.fd $S/worker$1-data*.qcow2 $S/worker$1-efi
  su_sql 1 "delete from worker_node_mac_history where node_id in (select node_id from worker_nodes where current_mac = '$2');
            delete from worker_nodes where current_mac = '$2'" >/dev/null
}
# node_of MAC: the node id of the worker with MAC, empty while it is not discovered.
node_of() { su_sql 1 "select node_id from worker_nodes where current_mac = '$1'"; }
# node_ip NODE: the InternalIP of the k3s node of worker NODE. reserved MAC: its address in Kea's host reservations.
node_ip() { vm 1 "sudo k3s kubectl get nodes -l appliance/node-id=$1 -o jsonpath='{.items[0].status.addresses[?(@.type==\"InternalIP\")].address}'"; }
reserved() { su_sql 1 "select '0.0.0.0'::inet + ipv4_address from hosts where dhcp_identifier = decode(replace('$1', ':', ''), 'hex') and dhcp_identifier_type = 0"; }
# preconfig NODE BODY: PUT the pre-config. The body goes in a variable, never inline with commas.
preconfig() { code -X PUT -d "$2" $U/api/nodes/$1/pre-config; }
# join_worker W MAC [POOL]: boot worker W, wait for discovery, give it a pre-config in POOL (default kube) without
# mounts, reboot it and wait until it is Ready. Prints the node id.
join_worker() {
  local node body
  boot_worker "$1" "$2"
  wait_until 900 "worker$1 discovered" "[ -n \"\$(node_of $2)\" ]" >&2
  node=$(node_of $2)
  body="{\"pool\": \"${3:-kube}\", \"mounts\": []}"
  check "pre-config worker$1" "$(preconfig $node "$body")" 200 >&2
  check "reboot worker$1" "$(code -X POST $U/api/nodes/$node/reboot)" 200 >&2
  wait_until 1500 "worker$1 Ready" "[ \"\$(su_sql 1 \"select k8s_ready::text from worker_nodes where node_id = '$node'\")\" = true ]" >&2
  echo $node
}
# deprovision NODE: drain, power off and delete the worker through the operation queue, and wait for the result.
deprovision() {
  local op st
  op=$(api -X POST $U/api/nodes/$1/deprovision | json '["op_id"]') || { echo "FAIL deprovision request"; exit 1; }
  wait_until 900 "deprovision finished" "st=\$(su_sql 1 \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
  check "deprovision done" "$(su_sql 1 "select state from node_ops where op_id = $op")" done
}

# upload ID ARCH ROLE FILE: send FILE in 8 MB parts. Prints 200, or the first other status.
upload() {
  local id=$1 arch=$2 role=$3 file=$4 total off=0 st chunk=$((8 * 1024 * 1024))
  total=$(wc -c < "$file" | tr -d ' ')
  while [ $off -lt "$total" ]; do
    st=$(dd if="$file" bs=$chunk skip=$((off / chunk)) count=1 2>/dev/null | curl -sk --max-time 120 -b $C -c $C \
      -H 'Sec-Fetch-Site: same-origin' -H 'Content-Type: application/octet-stream' --data-binary @- -X PUT \
      -o /dev/null -w '%{http_code}' "$U/api/images/$id/files/$arch/$role?offset=$off")
    [ "$st" = 200 ] || { echo "$st"; return; }
    off=$((off + chunk)); [ $off -gt "$total" ] && off=$total
  done
  echo 200
}
# root_file DIR: the root file of a recipe output, the one that is not vmlinuz, initrd or kernel-args.
root_file() { local f; for f in "$1"/*; do case "${f##*/}" in vmlinuz | initrd | kernel-args) ;; *) echo "${f##*/}"; return ;; esac; done; }
# new_version NAME DIR ARCH [EXTRA]: upload the recipe output DIR as the next version of NAME for ARCH, with EXTRA
# added to its kernel arguments, and finish it. Prints the image id.
new_version() {
  local r id root dir=$2 arch=$3; root=$(root_file "$2")
  r=$(python3 - "$1" "$2" "$3" "$root" "${4:-}" <<'EOF' | api -X POST -d @- $U/api/images
import hashlib, json, os, sys
name, img, arch, root, extra = sys.argv[1:]
def f(n):
    p = os.path.join(img, n)
    return {"name": n, "size": os.path.getsize(p), "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest()}
args = (open(os.path.join(img, "kernel-args")).read().strip() + " " + extra).strip()
print(json.dumps({"name": name, "kernel_args": args,
                  "arches": {arch: {"files": {"kernel": f("vmlinuz"), "initrd": f("initrd"), "root": f(root)}}}}))
EOF
)
  id=$(echo "$r" | json '["id"]') || { echo "FAIL create $1: $r" >&2; exit 1; }
  local role file; for role in kernel initrd root; do
    case $role in kernel) file=vmlinuz ;; initrd) file=initrd ;; root) file=$root ;; esac
    check "upload $role" "$(upload "$id" "$arch" "$role" "$dir/$file")" 200 >&2
  done
  check "finish" "$(code -X POST $U/api/images/$id/finish)" 200 >&2
  echo "$id"
}
