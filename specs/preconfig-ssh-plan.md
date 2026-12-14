# Plan: SSH and disk tools on pre-config workers (roadmap feature 7)

## Decisions (2026-12-13)

- Login is as `root` with a public key, from one list for all pre-config workers. No password login. A node with no
  stored key runs no `sshd`.
- Host keys are new on every boot (workers are ephemeral). The worker reports the fingerprint of its ed25519 host key in
  the discovery post, and the UI shows it next to the `ssh` command. The operator compares it once.
- Pre-config accepts partitions, LVM volumes and RAID arrays as well as whole disks (roadmap decision).
- Configured workers get no `sshd` from this feature.

## Assumptions

- The operator reaches a worker from an admin node or through it (`ssh -J <user>@<external VIP> root@<worker ip>`).
  The workers sit on the internal network only.
- The worker installs its packages with `apk add` from the Alpine repository in the boot manifest, as the bootstrap
  already does for `python3`. A worker that cannot reach the repository gets no tools and no `sshd`, and the UI says so.
- Public keys are not secret. The internal API serves them to any leased address.

## What exists today

- `templates/worker/discover.sh` is plain sh and busybox only. It posts hardware facts once, then posts a heartbeat
  every 30 seconds. A heartbeat that fails posts the facts again, and the post updates `hw_facts` of the node.
- Disks carry `name`, `size_bytes`, `rotational` and the ids `uuid` (filesystem), `serial` and `wwn`. Pre-config names a
  mount by one of them (`pools.disk_id`), and `alpine_ops.write_fstab` formats an empty device and writes the
  filesystem UUID to fstab.
- `write_fstab` decides that a device is empty from `blkid` output alone. S0 shows that busybox 1.38 `blkid` prints
  `PTTYPE` for a disk with a partition table and `PARTUUID` for an empty partition. Neither is empty output, so a
  partitioned disk is not formatted by accident, but an empty partition ends in "no filesystem UUID" and an exit.
  Step S3 tests for `TYPE=` instead.

## Design

### SSH keys

Table `worker_ssh_keys` (id, label, public_key, fingerprint, created_by, created_at). A key is one line: type, base64
blob and an optional comment. The type is `ssh-ed25519`, `ecdsa-sha2-nistp256`, `-nistp384`, `-nistp521`,
`sk-ssh-ed25519@openssh.com`, `sk-ecdsa-sha2-nistp256@openssh.com` or `ssh-rsa` (3072 bits or more). A line with
options (`command=`, `from=`), a second line or a blob whose inner type differs is refused. At most 50 keys of 2 KiB.

- `GET/POST /api/ssh-keys`, `DELETE /api/ssh-keys/<id>`: session routes, the same checks as the other admin routes.
- `GET /inventory/ssh-keys`: internal listener, leased address only. It returns the keys as one `authorized_keys` text.

### Worker side (discover.sh)

1. Post the facts first, so the node appears at once.
2. In the background: `apk add openssh` (small), then the tools `parted`, `sfdisk`, `util-linux` (`lsblk`, `wipefs`),
   `e2fsprogs`, `xfsprogs`, `lvm2`, `mdadm` and `blkid` support. Retry until it works.
3. Each heartbeat: fetch the keys. With at least one key, write `/root/.ssh/authorized_keys` and start `sshd` with
   `PasswordAuthentication no`, `KbdInteractiveAuthentication no` and `PermitRootLogin prohibit-password`. With none,
   stop `sshd`.
4. Each heartbeat: read the disks again. When the facts differ from the last post, post them again. A change shows in
   the UI within 30 seconds, and nothing needs a button.
5. Facts gain `ssh`: `{"state": "installing|no-keys|ready", "host_key": "SHA256:..."}`.

### Disk model

Each entry of `disks` gains `kind`: `disk`, `partition`, `lvm` or `raid`, and `parent` (the name of the disk, or of the
first member of a volume). It also gains `fstype` when `blkid` reports one. The ids per kind:

| Kind | Ids | Named in pre-config by |
|---|---|---|
| disk | `uuid`, `serial`, `wwn` | as today |
| partition | `uuid`, `partuuid` | `uuid:` when it holds a filesystem, else `partuuid:` |
| lvm | `uuid`, `lv` (the device mapper name, `vg-lv`) | `uuid:`, else `lv:` |
| raid | `uuid`, `md_uuid` | `uuid:`, else `md:` |

- Pool match rules count `kind: disk` entries only (and entries with no `kind`, which older nodes post), so a partition
  never counts as a disk in `min_disks` or the size and solid state rules.
- A device that holds a filesystem (`TYPE=` in `blkid`) is not formatted. A device with a partition table (`PTTYPE=`), or
  that another device holds (`/sys/block/<dev>/holders` is not empty: a PV, a RAID member), is refused with a message.

### Boot of a configured worker

When a mount names an `lv:` or `md:` device, the bootstrap installs `lvm2` or `mdadm`, assembles the arrays
(`mdadm --assemble --scan`), activates the volume groups (`vgchange -ay`) and then mounts as today. fstab keeps the
filesystem UUID. Workers boot from the network every time, so this runs on every boot.

### UI

- Admin page, new panel "SSH keys": list (label, fingerprint, added by, date), add form, delete.
- Pre-config form: each device in the choice list shows kind, size, filesystem and what it sits on, for example
  `sda1 partition 20 GiB, empty`. The `ssh` command and the host key fingerprint sit above the form, with the state
  `installing`, `no-keys` or `ready`.

## Steps

S0 (done 2026-12-13, results below). Facts on a live worker VM. Check: a note in this file, no code.
S1. Migration, key validation, the 3 routes, unit tests. Check: the API refuses each bad key form.
S2. `discover.sh`: sshd, tools, key refresh, re-report. Backend parses `ssh` and `kind`. Check: the VM test logs in
    with a key from an admin node, password login fails, and removing the key stops `sshd` within 60 seconds.
S3. Disk model and the format guard: facts, `pools.disk_id`, pool rules, `alpine_ops._find_disk` and a refusal to format
    a device with partitions or holders. Check: unit tests, then a VM test that a partitioned disk stays untouched.
S4 (done). LVM and RAID on boot, in `alpine_ops`. Check: a worker with an LV and a RAID1 array mounts both after 2 reboots
    and keeps its data.
S5 (done). Admin UI: the keys panel and the pre-config changes. Check: page and script served, ids exist, one look in a browser.
S6 (done). `preconfigtest.sh` end to end, `docs/operations.md` and `docs/architecture.md`, roadmap status. Check: the test passes.

## S0 results

Run on the worker `kube-7` (Alpine 3.25.0, kernel 7.3.7-1-virt, busybox 1.38) through a privileged pod that entered
the host namespaces, with loop devices as disks. The worker has no real disk, so the VM test needs extra disks
(`WORKER_DISK` gives one, S2 extends it to 3).

- Repository: `https://dl-cdn.alpinelinux.org/alpine/v3.25/main`, reachable through the admin node. `apk add` of
  `openssh parted sfdisk util-linux e2fsprogs xfsprogs lvm2 mdadm` took 53 seconds, 119 packages, 77.9 MiB. The root is
  tmpfs, so the packages use RAM. A worker with under 1 GiB of RAM needs a smaller set. The first `apk add` is `openssh`
  alone, so `sshd` starts early.
- Before the install the image has busybox `blkid`, `lsblk` (limited), `findfs`. It has no `parted`, `sfdisk`,
  `wipefs`, `mdadm`, `lvm`, `sshd`.
- Modules for loop, device mapper and md load on demand. `modprobe -n` does not exist in busybox.
- `blkid`: a disk with a table prints `PTUUID` and `PTTYPE`. A partition prints `UUID` and `TYPE` when it holds a
  filesystem and only `PARTUUID` when empty. An empty LV and an empty md array print nothing.
- Partitions: `/sys/block/<disk>/<disk>pN` exists, and `/sys/class/block/<name>/partition` holds the number.
  `findfs PARTUUID=<id>` resolves an empty partition.
- LVM: `/sys/block/dm-N/dm/name` is `vg-lv` and `dm/uuid` starts with `LVM-`. The device is `/dev/mapper/<name>`.
  A PV partition lists `dm-N` in its `holders`.
- RAID: `/sys/block/mdN/md/uuid` holds the array UUID (`48785113-c8c5-3531-9b69-75118a35385a`), the same 32 hex digits
  as `mdadm --detail --export` shows as `MD_UUID`. mdadm is not needed to read it. A member lists `mdN` in its
  `holders`. After `mdadm --assemble --scan` the device is `md0` or another number, so the UUID names the array.
- `ssh-keygen -A` makes the host keys in under a second. `ssh-keygen -lf` gives `SHA256:...` for the ed25519 key.
  `sshd -t` passes with the default config. `root` has the shell `/bin/sh`.

Consequence for the design: discovery reads everything from `/sys` and busybox `blkid`, so the first post needs no
package. `util-linux` `lsblk -J` would be shorter, but it arrives 53 seconds late, so there is one code path.

## Limits and risks

- `apk add` needs the repository. The state `installing` stays until it works, and the UI says that no tool is there.
- Anyone on the internal network can read the public keys and can reach `sshd`. Only the key holders log in.
- A key removed in the UI works until the worker's next heartbeat (30 seconds).
- Wiping or partitioning a disk over SSH is the operator's act. The appliance only reports the result.
- The heartbeat re-reads the disks every 30 seconds. `lsblk`, `blkid` and `/sys` cost a few milliseconds each.
