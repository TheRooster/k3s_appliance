#!/usr/bin/env python3
"""Operation library for every worker image (design doc 5.3). Standard library only.
Every operation can run again without changing a node that already matches.
BOOTSTRAP_DRY_RUN=1 prints the commands and writes nothing. BOOTSTRAP_FSTAB moves the fstab path.
The image contract (worker-images/README.md) puts every tool in the image, so nothing is installed here.
The backend appends each init adapter file (<init>_ops.py) to this file. Each one adds an adapter to INITS, and
join_k3s uses the adapter whose detect() matches the init system that runs the node."""
# ruff: noqa: F821
import os
import re
import shutil
import subprocess
import sys
import time
import uuid

DRY = os.environ.get("BOOTSTRAP_DRY_RUN") == "1"
FSTAB = os.environ.get("BOOTSTRAP_FSTAB", "/etc/fstab")
SYS_BLOCK = os.environ.get("BOOTSTRAP_SYS_BLOCK", "/sys/block")
SYS_CLASS_BLOCK = os.environ.get("BOOTSTRAP_SYS_CLASS_BLOCK", "/sys/class/block")
DEV = os.environ.get("BOOTSTRAP_DEV", "/dev")
NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
DISK = re.compile(r"^[A-Za-z0-9_.-]+$")
# What the admin node stores for a device: uuid:, partuuid:, lv:, md:, serial: or wwn: and a token that
# discover.sh made.
DISK_ID = re.compile(r"^(uuid|partuuid|lv|md|serial|wwn):[A-Za-z0-9._-]{1,128}$")
# Signatures of a device that belongs to a volume or an encrypted container. Nothing mounts or formats one.
MEMBER_TYPES = ("linux_raid_member", "LVM2_member", "crypto_LUKS", "zfs_member", "isw_raid_member", "ddf_raid_member")
FS_TOOLS = {"ext4": ("mkfs.ext4", "e2fsprogs"), "xfs": ("mkfs.xfs", "xfsprogs")}


def _run(argv, env=None, check=True):
    print("+ " + " ".join(argv), flush=True)
    if DRY:
        return subprocess.CompletedProcess(argv, 0, "", "")
    done = subprocess.run(argv, capture_output=True, text=True, env=env)
    if check and done.returncode != 0:
        sys.exit("failed: %s\n%s%s" % (" ".join(argv), done.stdout, done.stderr))
    return done


def _write_if_changed(path, text):
    try:
        with open(path) as f:
            if f.read() == text:
                return False
    except FileNotFoundError:
        pass
    if not DRY:
        tmp = path + ".new"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    return True


def require_tool(command, package):
    """Stop the script when the image lacks a tool. The message names the package to add to the image."""
    if DRY or shutil.which(command):
        return
    sys.exit("failed: the image has no %s (package %s). Add it to the image" % (command, package))


def set_hostname(name):
    """Writes the kernel's hostname directly, because some images (Arch) have no hostname command."""
    if not NAME.match(name):
        sys.exit("bad hostname: %r" % name)
    _write_if_changed("/etc/hostname", name + "\n")
    print("+ hostname " + name, flush=True)
    if not DRY:
        with open("/proc/sys/kernel/hostname", "w") as f:
            f.write(name)


def wait_for_network():
    """The image brings up DHCP before the hook runs. This waits up to 60 s for the default route."""
    if DRY:
        return
    for _ in range(60):
        if _run(["ip", "-o", "route", "show", "default"], check=False).stdout.strip():
            return
        time.sleep(1)
    sys.exit("failed: the image brought up no default route within 60 s")


def _settle_devices():
    """Wait until the device manager made the nodes of new devices: udev where the image has it, else mdev."""
    if shutil.which("udevadm"):
        _run(["udevadm", "settle", "--timeout=30"], check=False)
    else:
        _run(["mdev", "-s"], check=False)


def _wait_for_modules():
    """The kernel modules can mount late (the modloop of Alpine). Wait up to 60 s for the running kernel's."""
    if DRY:
        return
    moddir = "/lib/modules/" + os.uname().release
    for _ in range(60):
        if os.path.isdir(moddir):
            return
        time.sleep(1)


def _mounted(point):
    try:
        with open("/proc/mounts") as f:
            return any(line.split()[1] == point for line in f)
    except OSError:
        return False


def _token(text):
    """The safe token discover.sh makes of a serial or WWN: other characters become _, the ends are trimmed."""
    return re.sub(r"^_+|_+$", "", re.sub(r"[^A-Za-z0-9._-]", "_", text))


def _read(path, offset, size):
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


def _partuuid(name):
    """The PARTUUID of the partition with this kernel name, read from the partition table of its disk. busybox
    blkid prints no PARTUUID for a partition without a filesystem, and busybox findfs cannot look one up. A GPT
    partition has its unique GUID, and an MBR partition has the disk signature and the partition number."""
    base = "%s/%s" % (SYS_CLASS_BLOCK, name)
    try:
        with open(base + "/partition") as f:
            number = int(f.read().strip())
        disk = os.path.basename(os.path.dirname(os.path.realpath(base)))
        with open("%s/%s/queue/logical_block_size" % (SYS_CLASS_BLOCK, disk)) as f:
            sector = int(f.read().strip())
        path = "%s/%s" % (DEV, disk)
        header = _read(path, sector, 92)
        if header[:8] == b"EFI PART":
            entries = int.from_bytes(header[72:80], "little") * sector
            size = int.from_bytes(header[84:88], "little")
            entry = _read(path, entries + (number - 1) * size, 16 + 16)
            return str(uuid.UUID(bytes_le=entry[16:32])) if len(entry) == 32 else ""
        mbr = _read(path, 440, 6)
        if len(mbr) == 6 and _read(path, 510, 2) == b"\x55\xaa":
            return "%08x-%02x" % (int.from_bytes(mbr[:4], "little"), number)
    except (OSError, ValueError):
        pass
    return ""


def _find_partuuid(value):
    """The partition with this PARTUUID, from the partitions that /sys lists."""
    try:
        names = sorted(os.listdir(SYS_CLASS_BLOCK))
    except OSError:
        return ""
    for name in names:
        if os.path.exists("%s/%s/partition" % (SYS_CLASS_BLOCK, name)) and _partuuid(name).lower() == value.lower():
            return "/dev/" + name
    return ""


def _find_md(value):
    """The device of the RAID array with this UUID (32 hex digits), whatever number the kernel gave it."""
    for block in sorted(os.listdir(SYS_BLOCK)):
        if not block.startswith("md"):
            continue
        try:
            with open("%s/%s/md/uuid" % (SYS_BLOCK, block)) as f:
                if f.read().strip().replace("-", "") == value:
                    return "/dev/" + block
        except OSError:
            continue
    return ""


def _find_disk(ident):
    """The device path that an identifier names: a disk, a partition, an LVM volume or a RAID array. A bare name
    such as sda is a mount saved before devices had identifiers."""
    if DISK_ID.match(ident):
        kind, _, value = ident.partition(":")
        if kind in ("uuid", "partuuid"):
            dev = _run(["findfs", "%s=%s" % (kind.upper(), value)], check=False).stdout.strip()
            dev = dev or (_find_partuuid(value) if kind == "partuuid" else "")
            if dev:
                return dev
        elif kind == "lv":
            if os.path.exists("/dev/mapper/" + value):
                return "/dev/mapper/" + value
        elif kind == "md":
            dev = _find_md(value)
            if dev:
                return dev
        else:
            names = ("serial", "device/serial") if kind == "serial" else ("wwid", "device/wwid")
            for block in sorted(os.listdir("/sys/block")):
                for name in names:
                    try:
                        with open("/sys/block/%s/%s" % (block, name)) as f:
                            if _token(f.read()) == value:
                                return "/dev/" + block
                    except OSError:
                        continue
        if DRY:
            return "/dev/disk-" + value
        sys.exit("no disk found for %s" % ident)
    if not DISK.match(ident):
        sys.exit("bad disk identifier: %r" % ident)
    return "/dev/" + ident


def _blkid_field(info, field):
    """The value of a field in busybox blkid output. The space in front keeps UUID apart from PARTUUID and TYPE
    apart from PTTYPE."""
    found = re.search(r' %s="([^"]*)"' % field, info)
    return found.group(1) if found else ""


def _partitioned(dev):
    """True when the disk has partitions or a partition table. busybox blkid prints nothing for a partitioned disk,
    so the answer comes from /sys (the partitions are listed under the disk) and from the first sectors: a GPT
    header sits at the second sector and an MBR ends its first sector with 55 AA. A partition itself has no table."""
    name = os.path.basename(os.path.realpath(dev))
    base = "%s/%s" % (SYS_CLASS_BLOCK, name)
    try:
        if os.path.exists(base + "/partition"):
            return False
        if any(os.path.exists("%s/%s/partition" % (base, child)) for child in os.listdir(base)):
            return True
        try:
            with open(base + "/queue/logical_block_size") as f:
                sector = int(f.read().strip())
        except (OSError, ValueError):
            sector = 512
        path = "%s/%s" % (DEV, name)
        return _read(path, sector, 8) == b"EFI PART" or _read(path, 510, 2) == b"\x55\xaa"
    except OSError:
        return False


MD_MAGIC = bytes.fromhex("fc4e2ba9")  # 0xa92b4efc, little endian


def _member_signature(dev):
    """The kind of volume member that dev is, read from its sectors. busybox blkid does not know LVM, RAID or LUKS
    signatures, and the holders in /sys are empty until the volume group or the array is started, so a member
    would look blank. Empty when no member signature is found."""
    name = os.path.basename(os.path.realpath(dev))
    path = "%s/%s" % (DEV, name)
    try:
        with open("%s/%s/size" % (SYS_CLASS_BLOCK, name)) as f:
            size = int(f.read().strip()) * 512
    except (OSError, ValueError):
        size = 0
    try:
        if _read(path, 0, 6) == b"LUKS\xba\xbe":
            return "crypto_LUKS"
        if any(_read(path, sector, 8) == b"LABELONE" for sector in (0, 512, 1024, 1536)):
            return "LVM2_member"
        # RAID metadata 1.1 sits at the start, 1.2 at 4 KiB, 1.0 near the end and 0.90 at the last 64 KiB boundary.
        spots = [0, 4096]
        if size:
            spots += [(size & ~4095) - 8192, (size & ~65535) - 65536]
        if any(spot >= 0 and _read(path, spot, 4) == MD_MAGIC for spot in spots):
            return "linux_raid_member"
    except OSError:
        pass
    return ""


def _holders(dev):
    """The devices that hold dev (a PV in a volume group, a RAID member)."""
    name = os.path.basename(os.path.realpath(dev))
    try:
        return sorted(os.listdir("/sys/class/block/%s/holders" % name))
    except OSError:
        return []


# Kernel modules for volume groups and RAID. On a diskless node they sit in the modloop, which mounts late.
VOLUME_MODULES = ["dm_mod", "md_mod", "raid0", "raid1", "raid10", "raid456"]


def _volume_members():
    """The kinds of LVM and RAID member among the block devices. Disks and partitions only: a volume or an array
    is not a member of itself."""
    found = set()
    try:
        names = sorted(os.listdir(SYS_CLASS_BLOCK))
    except OSError:
        return found
    for name in names:
        if name.startswith(("loop", "ram", "dm-", "md", "sr", "fd", "nbd")):
            continue
        kind = _member_signature("/dev/" + name)
        if kind in ("LVM2_member", "linux_raid_member"):
            found.add(kind)
    return found


def activate_volumes():
    """Start the RAID arrays and the LVM volume groups on the disks, so that a mount can name a volume or an array,
    or a filesystem that lives on one. RAID starts first, since an array can be a physical volume. Each step is safe
    to run again."""
    found = _volume_members()
    if not found:
        return
    _wait_for_modules()
    for name in VOLUME_MODULES:
        _run(["modprobe", name], check=False)
    if "linux_raid_member" in found:
        require_tool("mdadm", "mdadm")
        # No config file exists on a diskless node, so the arrays are listed from the members themselves.
        config = _run(["mdadm", "--examine", "--scan"], check=False).stdout
        _write_if_changed("/tmp/mdadm.conf", config)
        _run(["mdadm", "--assemble", "--scan", "--run", "--config=/tmp/mdadm.conf"], check=False)
    if "LVM2_member" in found or "linux_raid_member" in found:
        require_tool("vgchange", "lvm2")
        _run(["vgscan", "--mknodes"], check=False)
        _run(["vgchange", "-ay"], check=False)
    _settle_devices()


def write_fstab(mounts):
    """mounts: list of {disk, mountpoint, fstype}, disk being uuid:, partuuid:, lv:, md:, serial: or wwn: and a
    value. An empty device gets a filesystem, a device that already holds one is left alone. A device with a
    partition table, a holder or a volume member signature is refused. fstab entries use the filesystem UUID and
    never a device name, because device names change between boots."""
    if mounts:
        activate_volumes()
    for m in mounts:
        disk, point, fs = m["disk"], m["mountpoint"], m["fstype"]
        if fs not in FS_TOOLS or not point.startswith("/"):
            sys.exit("bad mount entry: %r" % (m,))
        dev = _find_disk(disk)
        tool, package = FS_TOOLS[fs]
        # busybox blkid exits 0 and prints nothing for a blank device. An empty partition prints only its PARTUUID,
        # and a disk with a partition table prints PTTYPE, so only TYPE= tells that a filesystem is there.
        info = _run(["blkid", dev], check=False).stdout
        have = _blkid_field(info, "TYPE")
        if have in MEMBER_TYPES:
            sys.exit("%s is a %s, so it cannot be mounted" % (dev, have))
        if not have:
            member = _member_signature(dev)
            if member:
                sys.exit("%s is a %s, so it cannot be mounted" % (dev, member))
            if _blkid_field(info, "PTTYPE") or _partitioned(dev):
                sys.exit("%s has a partition table, so it is not formatted. Mount one of its partitions" % dev)
            held = _holders(dev)
            if held:
                sys.exit("%s is used by %s, so it is not formatted" % (dev, ", ".join(held)))
            require_tool(tool, package)
            _run([tool, dev])
        elif have != fs:
            sys.exit("%s holds a %s filesystem, and the pre-config says %s" % (dev, have, fs))
        # busybox blkid has no -o value, so the UUID comes out of its  /dev/x: UUID="..." TYPE="..."  line.
        found = re.search(r' UUID="([^"]+)"', _run(["blkid", dev], check=False).stdout)
        uuid = found.group(1) if found else ""
        if not uuid and DRY:
            uuid = "DRY-RUN"
        if not uuid:
            sys.exit("no filesystem UUID on %s, so it cannot go into fstab" % dev)
        line = "UUID=%s %s %s defaults 0 2" % (uuid, point, fs)
        try:
            with open(FSTAB) as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            lines = []
        kept = [ln for ln in lines if len(ln.split()) < 2 or ln.split()[1] != point or ln.lstrip().startswith("#")]
        _write_if_changed(FSTAB, "\n".join(kept + [line]) + "\n")
        if not DRY:
            os.makedirs(point, exist_ok=True)
        if not _mounted(point):
            # busybox mount does not resolve a UUID= entry on every kernel, so mount the device found above.
            _run(["mount", "-t", fs, dev, point])


# Kernel modules that k3s, kube-proxy and the CNI need. A missing one is skipped, because kernels
# differ: some build these in, and a module a kernel lacks is not an error.
K3S_MODULES = ["br_netfilter", "nf_conntrack", "nf_tables", "nft_compat", "nft_chain_nat", "nft_ct",
               "nft_masq", "nft_counter", "ip_tables", "iptable_nat", "iptable_mangle", "xt_conntrack", "xt_comment",
               "xt_mark", "xt_MASQUERADE", "xt_nat", "vxlan"]


POD_CHAIN = "K8S-APPLIANCE-PODS"


def isolate_pods(internal_cidr, open_ports):
    """Drop the connections that pods start to the internal network, except to open_ports. Without this, a pod
    reaches the iPXE and bootstrap URLs of its own node, and the DHCP and TFTP servers of the admin nodes (security
    review finding 3). The node itself is not affected: its own traffic does not pass FORWARD. The rules sit in the
    mangle table, which runs before the filter rules that k3s, kube-proxy and flannel write."""
    require_tool("iptables", "iptables")
    if not DRY:
        _load_kernel_modules()
    ipt = ["iptables", "-w", "-t", "mangle"]
    if _run(ipt + ["-n", "-L", POD_CHAIN], check=False).returncode != 0:
        _run(ipt + ["-N", POD_CHAIN])
    _run(ipt + ["-F", POD_CHAIN])
    # Replies to connections that the admin nodes start, such as haproxy to a pod of a Service.
    _run(ipt + ["-A", POD_CHAIN, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "RETURN"])
    for port in open_ports:
        _run(ipt + ["-A", POD_CHAIN, "-p", "tcp", "--dport", str(int(port)), "-j", "RETURN"])
    _run(ipt + ["-A", POD_CHAIN, "-j", "DROP"])
    jump = ["FORWARD", "-d", internal_cidr, "-j", POD_CHAIN]
    if _run(ipt + ["-C"] + jump, check=False).returncode != 0:
        _run(ipt + ["-I"] + jump)


def _load_kernel_modules():
    _wait_for_modules()
    print("+ modprobe " + " ".join(K3S_MODULES), flush=True)
    for name in K3S_MODULES:
        done = subprocess.run(["modprobe", name], capture_output=True, text=True)
        if done.returncode != 0:
            print("modprobe %s failed: %s" % (name, (done.stdout + done.stderr).strip()), flush=True)


def _fs_type(path):
    while not os.path.exists(path):
        path = os.path.dirname(path)
    return _run(["stat", "-f", "-c", "%T", path], check=False).stdout.strip()


# The init adapters. Each <init>_ops.py appends one object with: name, detect(), start(service), restart(service),
# state(service) giving running, starting or stopped, logs(service) giving the service's log text, and
# report(service) giving the commands whose output explains a failure.
INITS = []
SERVICE = "k3s-agent"
DATA_DIR = "/var/lib/rancher"
# Filesystems that hold the root of a diskless node: RAM itself, or the overlay of an image on RAM.
RAM_FS = ("tmpfs", "ramfs", "overlayfs", "overlay")


def _init():
    """The adapter of the init system that runs this node."""
    for adapter in INITS:
        if adapter.detect():
            return adapter
    try:
        pid1 = os.readlink("/proc/1/exe")
    except OSError:
        pid1 = "unknown"
    sys.exit("failed: no init adapter matches PID 1 (%s). Adapters: %s" % (pid1, ", ".join(a.name for a in INITS)))


def _selinux():
    return os.path.exists("/sys/fs/selinux/enforce")


def join_k3s(server_url, token, node_name, labels, version=None, node_password=None):
    init = _init()
    if not DRY and init.state(SERVICE) == "running":
        return
    if node_password and not DRY:
        os.makedirs("/etc/rancher/node", exist_ok=True)
        fd = os.open("/etc/rancher/node/password", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(node_password + "\n")
    if not DRY:
        _load_kernel_modules()
    # The overlay of an image root has as much space as the image's initramfs gives it (781 MB on Rocky). A data
    # directory with no disk mounted on it gets its own tmpfs, so container images can use half the RAM.
    if not _mounted(DATA_DIR) and _fs_type(DATA_DIR) in RAM_FS:
        if not DRY:
            os.makedirs(DATA_DIR, exist_ok=True)
        _run(["mount", "-t", "tmpfs", "-o", "mode=0755", "tmpfs", DATA_DIR])
        if _selinux():
            _run(["restorecon", "-R", DATA_DIR], check=False)
    script = "/tmp/k3s-install.sh"
    _run(["curl", "-sfL", "-o", script, "https://get.k3s.io"])
    # The token travels in the environment, so it never shows in the process list. The k3s installer would install
    # k3s-selinux with a package manager. The contract puts k3s-selinux in an SELinux image instead.
    env = dict(os.environ, K3S_URL=server_url, K3S_TOKEN=token, INSTALL_K3S_SKIP_SELINUX_RPM="true",
               INSTALL_K3S_SKIP_START="true")
    if version:
        env["INSTALL_K3S_VERSION"] = version
    argv = ["sh", script, "agent", "--node-name", node_name]
    # containerd's overlayfs snapshotter cannot sit on tmpfs or on an overlay. A disk mounted at the data
    # directory keeps overlayfs.
    if _fs_type(DATA_DIR) in RAM_FS:
        argv += ["--snapshotter", "native"]
    for key, value in sorted(labels.items()):
        argv += ["--node-label", "%s=%s" % (key, value)]
    _run(argv, env=env)
    # The binary lands in /usr/local/bin with the label of its directory. It needs its policy label to start.
    if _selinux():
        _run(["restorecon", "-v", "/usr/local/bin/k3s"])
    init.start(SERVICE)
    if DRY:
        return
    # A kube-proxy or CNI failure at start makes the agent exit, so restart it up to 3 times.
    restarts = 0
    for _ in range(60):
        if "Successfully registered node" in init.logs(SERVICE):
            return
        if init.state(SERVICE) == "stopped" and restarts < 3:
            restarts += 1
            print("%s is not running, restart %d of 3" % (SERVICE, restarts), flush=True)
            _load_kernel_modules()
            init.restart(SERVICE)
        time.sleep(5)
    report = ""
    for cmd in init.report(SERVICE) + [["sh", "-c", "uname -r; stat -f -c %%T %s; lsmod | head -n 20" % DATA_DIR],
                                       ["sh", "-c", "dmesg | tail -n 15"]]:
        done = _run(cmd, check=False)
        report += "$ %s\n%s%s\n" % (" ".join(cmd), done.stdout, done.stderr)
    sys.exit("failed: %s did not register within 5 minutes (init %s)\n%s" % (SERVICE, init.name, report))


def report_active(url, node_id):
    """Tell the admin node that this node ran every step. Retries for 2 minutes."""
    if DRY:
        print("+ POST %s node_id=%s" % (url, node_id))
        return
    import json
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps({"node_id": node_id}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    for _ in range(24):
        try:
            urllib.request.urlopen(req, timeout=10).close()
            return
        except OSError:
            time.sleep(5)
    sys.exit("failed: could not report to " + url)
