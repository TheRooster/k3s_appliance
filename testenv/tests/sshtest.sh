#!/usr/bin/env bash
# SSH and disk tools on pre-config workers, step S2 (specs/preconfig-ssh-plan.md), on the Debian test cluster with one
# worker. The worker is deprovisioned and boots into discovery with a data disk. Then: sshd runs for a stored key and
# only a key logs in, the host key matches the fingerprint in the facts, the disk tools install, a disk that changes
# over SSH is reported again, and removing the last key stops sshd. The worker is configured again at the end.
# SKIP_DEPLOY=1 skips the copy and the install run. Stops at the first failure.
set -u -o pipefail
cd "$(dirname "$0")/../.." || exit 1
. testenv/tests/lib.sh
sql() { su_sql 1 "$1"; }
call() { api -o /dev/null -w '%{http_code}' -X "$1" ${3:+-d "$3"} "$U$2"; }
MAC=52:54:00:00:03:01
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
fact() { row "hw_facts #>> '{$1}'"; }
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
ssh-keygen -q -t ed25519 -N '' -C 'sshtest' -f "$TMP/key"
SSHO="-i /tmp/sshtest_key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR"
w() { vm 1 "ssh $SSHO root@$WIP \"$1\""; }
port22() { vm 1 "timeout 4 bash -c '</dev/tcp/$WIP/22' 2>/dev/null && echo open || echo closed"; }
keybody() { python3 -c "import json,sys; print(json.dumps({'label': 'sshtest', 'key': open(sys.argv[1]).read()}))" "$TMP/key.pub"; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
for n in 1 2; do copy_repo $n; d=$(rerun $n); echo "admin$n deploy: $d"; [ -n "$d" ] || { echo "FAIL admin$n deploy"; exit 1; }; done
fi
check "login" "$(login)" 200
sql "delete from worker_ssh_keys" >/dev/null
vm 1 "cat > /tmp/sshtest_key && chmod 600 /tmp/sshtest_key" < "$TMP/key"

echo "=== a worker in discovery, with a key stored"
check "the key" "$(call POST /api/ssh-keys "$(keybody)")" 201
ID=$(row node_id)
if [ -n "$ID" ]; then
  OLDIP=$(fact ip)
  op=$(api -X POST $U/api/nodes/$ID/deprovision | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])')
  wait_until 900 "removal finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
  check "removal done" "$(sql "select state from node_ops where op_id = $op")" "done"
fi
# Removing a configured worker powers it off. A worker that waits in discovery keeps running, and its address has no lease
# once the row is gone, so it gets the reboot request of its own port (any connection reboots it) and boots again.
[ -z "${OLDIP:-}" ] || vm 1 "timeout 3 bash -c 'echo > /dev/tcp/$OLDIP/7777' 2>/dev/null; true"
WORKER_DISK=1 $T worker
wait_until 1500 "the worker is known" "[ -n \"\$(row node_id)\" ]"
check "the worker has no pre-config" "$(row 'pre_config is null')" t
wait_until 900 "sshd is ready" "[ \"\$(fact ssh,state)\" = ready ]"
WIP=$(fact ip)
echo "worker address: $WIP"

echo "=== login"
check "a key logs in as root" "$(w 'id -un')" root
check "a password does not" "$(vm 1 "ssh -o PreferredAuthentications=password -o PubkeyAuthentication=no -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o LogLevel=ERROR root@$WIP true 2>&1 | grep -c 'Permission denied'")" 1
check "another key does not" "$(vm 1 "ssh-keygen -q -t ed25519 -N '' -f /tmp/other_key <<< y >/dev/null 2>&1; ssh -i /tmp/other_key -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o LogLevel=ERROR root@$WIP true 2>&1 | grep -c 'Permission denied'; rm -f /tmp/other_key*")" 1
check "authorized_keys holds the one key" "$(w 'wc -l < /root/.ssh/authorized_keys' | tr -d ' ')" 1
check "the host key matches the facts" "$(vm 1 "ssh-keyscan -t ed25519 $WIP 2>/dev/null | ssh-keygen -lf - | awk '{print \$2}'")" "$(fact ssh,host_key)"

echo "=== the disk tools"
wait_until 600 "the tools are installed" "[ \"\$(fact ssh,tools)\" = true ]"
check "every tool is there" "$(w 'for t in parted sfdisk wipefs lsblk blkid mdadm lvm mkfs.ext4 mkfs.xfs findfs; do command -v $t >/dev/null || echo missing-$t; done' | tr '\n' ' ')" ""

echo "=== a change of a disk is reported again"
# The data disk keeps its content between runs of the test VM, so start from a blank one.
w 'wipefs -a /dev/vda' >/dev/null
wait_until 120 "the data disk has no UUID" "[ -z \"\$(row \"(select d ->> 'uuid' from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'name' = 'vda')\")\" ]"
check "the data disk is reported without a UUID" "$(row "(select d ->> 'uuid' from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'name' = 'vda')" )" ""
w 'mkfs.ext4 -F -q /dev/vda' >/dev/null
wait_until 120 "the disk has a UUID in the facts" "[ -n \"\$(row \"(select d ->> 'uuid' from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'name' = 'vda')\")\" ]"
w 'wipefs -a /dev/vda' >/dev/null
wait_until 120 "the UUID is gone again" "[ -z \"\$(row \"(select d ->> 'uuid' from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'name' = 'vda')\")\" ]"

echo "=== no key, no sshd"
check "remove the key" "$(call DELETE /api/ssh-keys/sshtest)" 204
wait_until 120 "the state is no-keys" "[ \"\$(fact ssh,state)\" = no-keys ]"
check "port 22 is closed" "$(port22)" closed
check "the node is still reported" "$(row "status")" pre_config
check "add the key again" "$(call POST /api/ssh-keys "$(keybody)")" 201
wait_until 120 "the state is ready again" "[ \"\$(fact ssh,state)\" = ready ]"
check "the key logs in again" "$(w 'id -un')" root
sql "delete from worker_ssh_keys" >/dev/null

echo "=== configure the worker again"
ID=$(row node_id)
check "pre-config" "$(api -o /dev/null -w '%{http_code}' -X PUT -d '{"os": "alpine", "mounts": []}' $U/api/nodes/$ID/pre-config)" 200
check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
wait_until 1800 "the worker is active and Ready" "[ \"\$(row \"status || ' ' || coalesce(k8s_ready::text, '')\")\" = 'active true' ]"
echo "=== SSHTEST END"
