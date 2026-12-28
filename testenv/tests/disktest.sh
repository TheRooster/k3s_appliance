#!/usr/bin/env bash
# SSH and disk tools on pre-config workers, steps S3 and S4 (specs/preconfig-ssh-plan.md), on the Debian test cluster.
# The worker boots into discovery with 3 data disks. Over SSH it gets partitions, an LVM volume group with 2 volumes and
# a RAID1 array. Checks: the facts name every kind with its ids, pre-config refuses a device that another device uses,
# accepts partitions, volumes and arrays. A boot mounts 5 devices: an empty and a formatted partition, an empty volume,
# an empty array and a volume that holds a filesystem (named by its UUID, so the volume group must start first). The
# partition table, the PV and the RAID member stay untouched, and a second boot keeps the data on all of them.
# SKIP_DEPLOY=1 skips the copy and the install run. Stops at the first failure.
set -u -o pipefail
cd "$(dirname "$0")/../.." || exit 1
. testenv/tests/lib.sh
sql() { su_sql 1 "$1"; }
MAC=52:54:00:00:03:01
row() { sql "select $1 from worker_nodes where current_mac = '$MAC'"; }
fact() { row "hw_facts #>> '{$1}'"; }
dev() { row "(select d ->> '$2' from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'name' = '$1')"; }
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
ssh-keygen -q -t ed25519 -N '' -C 'disktest' -f "$TMP/key"
SSHO="-i /tmp/sshtest_key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=60 -o LogLevel=ERROR"
w() { vm 1 "ssh $SSHO root@$WIP \"$1\""; }
keybody() { python3 -c "import json,sys; print(json.dumps({'label': 'disktest', 'key': open(sys.argv[1]).read()}))" "$TMP/key.pub"; }
put_pre() { api -o /dev/null -w '%{http_code}' -X PUT -d "$1" $U/api/nodes/$ID/pre-config; }
mounts() { python3 -c "import json,sys; print(json.dumps({'os': 'alpine', 'mounts': [{'disk': d, 'mountpoint': '/m%d' % i, 'fstype': 'ext4'} for i, d in enumerate(sys.argv[1:])]}))" "$@"; }
# onworker CMD: run a command in the host namespaces of the configured worker (a privileged pod on that node).
onworker() {
  local b node
  b=$(printf '%s' "$1" | base64 | tr -d '\n')
  node=$(vm 1 "sudo k3s kubectl get nodes --no-headers -l '!node-role.kubernetes.io/control-plane' -o custom-columns=N:.metadata.name | head -1")
  printf 'apiVersion: v1\nkind: Pod\nmetadata: {name: dk}\nspec:\n  nodeName: %s\n  hostPID: true\n  restartPolicy: Never\n  containers:\n    - name: dk\n      image: busybox:1.36\n      securityContext: {privileged: true}\n      command: ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "sh", "-c", "echo %s | base64 -d | sh 2>&1"]\n' "$node" "$b" \
    | vm 1 "sudo k3s kubectl delete pod dk --ignore-not-found >/dev/null; sudo k3s kubectl apply -f - >/dev/null"
  wait_until 120 "the probe pod ended" "st=\$(vm 1 'sudo k3s kubectl get pod dk -o jsonpath={.status.phase}'); [ \"\$st\" = Succeeded ] || [ \"\$st\" = Failed ]" >/dev/null
  vm 1 "sudo k3s kubectl logs dk; sudo k3s kubectl delete pod dk >/dev/null"
}
configured() { [ "$(row "status || ' ' || coalesce(k8s_ready::text, '')")" = 'active true' ]; }

if [ -z "${SKIP_DEPLOY:-}" ]; then
echo "=== deploy"
deploy
fi
check "login" "$(login)" 200
sql "delete from worker_ssh_keys" >/dev/null
vm 1 "cat > /tmp/sshtest_key && chmod 600 /tmp/sshtest_key" < "$TMP/key"
check "the key" "$(api -o /dev/null -w '%{http_code}' -X POST -d "$(keybody)" $U/api/ssh-keys)" 201

echo "=== a worker in discovery with 3 disks"
ID=$(row node_id)
if [ -n "$ID" ]; then
  op=$(api -X POST $U/api/nodes/$ID/deprovision | python3 -c 'import json,sys; print(json.load(sys.stdin)["op_id"])')
  wait_until 900 "removal finished" "st=\$(sql \"select state from node_ops where op_id = $op\"); [ \"\$st\" = done ] || [ \"\$st\" = failed ]"
  check "removal done" "$(sql "select state from node_ops where op_id = $op")" "done"
fi
# A configured worker is powered off by its removal. A worker in discovery, or one whose boot failed, keeps running
# and has no lease once its row is gone, so a worker that is still up is powered off here before the new boot.
WPID=$(cat testenv/.state/worker.pid 2>/dev/null)
if [ -n "$WPID" ] && ps -p "$WPID" -o command= | grep -q qemu-system-; then kill "$WPID"; sleep 5; fi
WORKER_DISK=3 $T worker
wait_until 1500 "the worker is known" "[ -n \"\$(row node_id)\" ]"
wait_until 900 "sshd is ready and the tools are installed" "[ \"\$(fact ssh,state)\" = ready ] && [ \"\$(fact ssh,tools)\" = true ]"
WIP=$(fact ip)
ID=$(row node_id)
check "3 data disks" "$(row "(select count(*) from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'kind' = 'disk' and d ->> 'serial' like 'TESTDISK%')")" 3

echo "=== partitions, volumes and an array over SSH"
cat > "$TMP/setup.sh" <<'SH'
set -e
for d in vda vdb vdc; do wipefs -af /dev/$d >/dev/null; done
printf 'label: gpt\nsize=100MiB\n,\n' | sfdisk -q /dev/vda
printf 'label: gpt\nsize=100MiB\nsize=100MiB\n' | sfdisk -q /dev/vdc
# A diskless Alpine guest has no udev, so mdev -s makes the partition nodes after sfdisk.
mdev -s
sleep 2
# The data disk images keep the filesystems of an earlier run, and the new partitions lie over the same sectors.
wipefs -af /dev/vda1 /dev/vda2 /dev/vdc1 /dev/vdc2 >/dev/null
mkfs.ext4 -q /dev/vda1
pvcreate -ff -y /dev/vdb >/dev/null
vgcreate vgt /dev/vdb >/dev/null
lvcreate -y -L 300M -n data vgt >/dev/null
lvcreate -y -L 100M -n full vgt >/dev/null
mkfs.ext4 -q /dev/vgt/full
mdadm --create /dev/md0 --metadata=1.2 --level=1 --raid-devices=2 --run /dev/vdc1 /dev/vdc2 >/dev/null 2>&1
# The array and the empty volume lie over the sectors of an earlier run, so they start with no filesystem.
mdadm --wait /dev/md0 >/dev/null 2>&1 || true
wipefs -af /dev/md0 /dev/vgt/data >/dev/null
echo setup done
SH
# vm drops stderr, so call the ssh wrapper here to see why a login fails. The worker is a slow TCG guest that is still
# installing packages, so a login can need a second try.
SETUP=""
for try in 1 2 3; do
  SETUP=$(ADMIN=1 $T ssh "ssh $SSHO root@$WIP sh -s" < "$TMP/setup.sh" 2>&1)
  echo "$SETUP" | grep -qx 'setup done' && break
  echo "try $try: $(echo "$SETUP" | tail -3)"; sleep 20
done
check "the setup ran" "$(echo "$SETUP" | grep -x 'setup done')" "setup done"
# An aarch64 test worker also has the FAT disk of its iPXE binary, a disk with no serial. Its entries are not counted.
TESTDISKS="(select count(*) from jsonb_array_elements(hw_facts -> 'disks') d where not exists (select 1 from jsonb_array_elements(hw_facts -> 'disks') e where e ->> 'kind' = 'disk' and e ->> 'serial' is null and e ->> 'name' in (d ->> 'name', d ->> 'parent')))"
wait_until 150 "10 entries are reported" "[ \"\$(row \"$TESTDISKS\")\" = 10 ]"

echo "=== the facts"
check "vda is a disk with a partition table" "$(dev vda kind) $(dev vda ptable) $(dev vda serial)" "disk true TESTDISK1"
check "vda1 holds a filesystem" "$(dev vda1 kind) $(dev vda1 parent) $(dev vda1 fstype)" "partition vda ext4"
check "vda1 has a uuid and a partuuid" "$([ -n "$(dev vda1 uuid)" ] && [ -n "$(dev vda1 partuuid)" ] && echo both)" both
check "vda2 is empty with a partuuid" "$(dev vda2 kind) [$(dev vda2 uuid)] $([ -n "$(dev vda2 partuuid)" ] && echo has-partuuid)" "partition [] has-partuuid"
check "vdb is a PV that LVM holds" "$(dev vdb kind) $(dev vdb held) $(dev vdb fstype)" "disk true LVM2_member"
check "an empty volume" "$(row "(select d ->> 'kind' || ' ' || coalesce(d ->> 'uuid', '-') from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'lv' = 'vgt-data')")" "lvm -"
check "a volume with a filesystem" "$(row "(select d ->> 'kind' || ' ' || (d ->> 'fstype') from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'lv' = 'vgt-full')")" "lvm ext4"
check "vdc1 is held by the array" "$(dev vdc1 kind) $(dev vdc1 held) $(dev vdc1 fstype)" "partition true linux_raid_member"
check "the array has a 32 digit uuid" "$(dev md0 kind) $(dev md0 md_uuid | tr -d '\n' | wc -c | tr -d ' ')" "raid 32"
check "no loop devices" "$(row "(select count(*) from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'name' like 'loop%')")" 0

echo "=== pre-config"
check "a disk with partitions is refused" "$(put_pre "$(mounts serial:TESTDISK1)")" 400
check "a PV is refused" "$(put_pre "$(mounts serial:TESTDISK2)")" 400
check "an array member is refused" "$(put_pre "$(mounts "partuuid:$(dev vdc1 partuuid)")")" 400
check "a device that was not reported is refused" "$(put_pre "$(mounts partuuid:nope)")" 400
check "the message names the device" "$(api -X PUT -d "$(mounts serial:TESTDISK1)" $U/api/nodes/$ID/pre-config | grep -c 'serial:TESTDISK1 has partitions')" 1
MD=$(dev md0 md_uuid)
check "partitions, a volume and an array are accepted" "$(put_pre "$(mounts "uuid:$(dev vda1 uuid)" "partuuid:$(dev vda2 partuuid)" lv:vgt-data "md:$MD")")" 200

echo "=== a boot mounts 5 devices"
V1=$(dev vda1 uuid); V2=$(dev vda2 partuuid)
VF=$(row "(select d ->> 'uuid' from jsonb_array_elements(hw_facts -> 'disks') d where d ->> 'lv' = 'vgt-full')")
check "the volume with a filesystem has a uuid" "$([ -n "$VF" ] && echo yes)" yes
check "pre-config of 5 devices" "$(put_pre "$(mounts "uuid:$V1" "partuuid:$V2" lv:vgt-data "md:$MD" "uuid:$VF")")" 200
check "reboot" "$(api -o /dev/null -w '%{http_code}' -X POST $U/api/nodes/$ID/reboot)" 200
sleep 30
wait_until 1800 "the worker is active and Ready" "configured"
FSTAB=$(onworker 'cat /etc/fstab')
check "fstab has the 5 UUIDs" "$(echo "$FSTAB" | grep -cE '^UUID=[0-9a-f-]+ /m[0-4] ext4')" 5
# The stock Alpine fstab has /dev/cdrom and /dev/usbdisk lines, so only the lines for the 5 mounts count.
check "fstab names no device for the 5 mounts" "$(echo "$FSTAB" | grep -E ' /m[0-4] ' | grep -c '^/dev/')" 0
check "all 5 are mounted" "$(onworker 'grep -cE " /m[0-4] ext4 " /proc/mounts')" 5
check "the empty partition got a filesystem" "$(onworker 'blkid /dev/vda2' | grep -c 'TYPE="ext4"')" 1
check "the partition table is untouched" "$(onworker 'dd if=/dev/vda bs=512 skip=1 count=1 2>/dev/null | head -c 8')" "EFI PART"
check "no filesystem was made on the disk itself" "$(onworker 'blkid /dev/vda | grep -c TYPE=')" 0
# busybox blkid knows neither LVM nor RAID signatures, so the sectors are read.
check "the PV is untouched" "$(onworker 'dd if=/dev/vdb bs=512 skip=1 count=1 2>/dev/null | head -c 8')" "LABELONE"
check "the RAID member is untouched" "$(onworker 'dd if=/dev/vdc1 bs=1 skip=4096 count=4 2>/dev/null | od -An -tx1 | tr -d " "')" "fc4e2ba9"
check "the volume group and the array are active" "$(onworker 'ls /dev/mapper/vgt-data /dev/mapper/vgt-full >/dev/null 2>&1 && grep -c "^md" /proc/mdstat')" 1
FSU=$(onworker 'grep -E " /m[0-4] ext4 " /proc/mounts | cut -d" " -f1,2 | sort | cut -d" " -f2 | tr "\n" " "; blkid | sed -n "s/.* UUID=\"\([^\"]*\)\".*/\1/p" | sort | tr "\n" " "')
onworker 'for p in /m1 /m2 /m3 /m4; do echo kept-$p > $p/marker; done; sync' >/dev/null
check "a marker on each of the 4 writable mounts" "$(onworker 'cat /m1/marker /m2/marker /m3/marker /m4/marker | tr "\n" " "')" "kept-/m1 kept-/m2 kept-/m3 kept-/m4 "

echo "=== a second boot keeps the data"
# The reboot API serves only nodes that wait for pre-config, so a joined worker restarts through a privileged pod.
BOOT1=$(onworker 'cat /proc/sys/kernel/random/boot_id')
node=$(vm 1 "sudo k3s kubectl get nodes --no-headers -l '!node-role.kubernetes.io/control-plane' -o custom-columns=N:.metadata.name | head -1")
printf 'apiVersion: v1\nkind: Pod\nmetadata: {name: dk}\nspec:\n  nodeName: %s\n  hostPID: true\n  restartPolicy: Never\n  containers:\n    - name: dk\n      image: busybox:1.36\n      securityContext: {privileged: true}\n      command: ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "sh", "-c", "sync; reboot"]\n' "$node" \
  | vm 1 "sudo k3s kubectl delete pod dk --ignore-not-found >/dev/null; sudo k3s kubectl apply -f - >/dev/null"
sleep 60
booted_again() { [ -n "$(onworker 'cat /proc/sys/kernel/random/boot_id')" ] && [ "$(onworker 'cat /proc/sys/kernel/random/boot_id')" != "$BOOT1" ]; }
wait_until 1800 "the worker booted again" booted_again
wait_until 1800 "the worker is active and Ready again" "configured"
check "all 5 are mounted again" "$(onworker 'grep -cE " /m[0-4] ext4 " /proc/mounts')" 5
check "the markers are there" "$(onworker 'cat /m1/marker /m2/marker /m3/marker /m4/marker | tr "\n" " "')" "kept-/m1 kept-/m2 kept-/m3 kept-/m4 "
check "the mounts and the filesystems are the same" "$(onworker 'grep -E " /m[0-4] ext4 " /proc/mounts | cut -d" " -f1,2 | sort | cut -d" " -f2 | tr "\n" " "; blkid | sed -n "s/.* UUID=\"\([^\"]*\)\".*/\1/p" | sort | tr "\n" " "')" "$FSU"
check "the PV is still untouched" "$(onworker 'dd if=/dev/vdb bs=512 skip=1 count=1 2>/dev/null | head -c 8')" "LABELONE"
sql "delete from worker_ssh_keys" >/dev/null
echo "=== DISKTEST END"
