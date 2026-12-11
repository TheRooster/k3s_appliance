#!/usr/bin/env python3
"""Operation library for Alpine workers (design doc 5.3). Standard library only.
Every operation can run again without changing a node that already matches.
BOOTSTRAP_DRY_RUN=1 prints the commands and writes nothing. BOOTSTRAP_FSTAB moves the fstab path."""
import os
import re
import subprocess
import sys
import time

DRY = os.environ.get("BOOTSTRAP_DRY_RUN") == "1"
FSTAB = os.environ.get("BOOTSTRAP_FSTAB", "/etc/fstab")
NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
DISK = re.compile(r"^[A-Za-z0-9_.-]+$")
PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")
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


def set_hostname(name):
    if not NAME.match(name):
        sys.exit("bad hostname: %r" % name)
    _write_if_changed("/etc/hostname", name + "\n")
    if _run(["hostname"], check=False).stdout.strip() != name:
        _run(["hostname", name])


def install_package(name):
    if not PACKAGE.match(name):
        sys.exit("bad package name: %r" % name)
    if not DRY and _run(["apk", "info", "-e", name], check=False).returncode == 0:
        return
    _run(["apk", "add", "--no-cache", name])


def configure_network(mode="dhcp", iface=None):
    if mode != "dhcp":
        sys.exit("only dhcp is supported")
    if iface is None:
        route = _run(["ip", "-o", "route", "show", "default"], check=False).stdout.split()
        if "dev" in route:
            iface = route[route.index("dev") + 1]
        else:
            names = sorted(n for n in os.listdir("/sys/class/net") if n != "lo")
            iface = names[0] if names else sys.exit("no network interface found")
    text = "auto lo\niface lo inet loopback\n\nauto %s\niface %s inet dhcp\n" % (iface, iface)
    if _write_if_changed("/etc/network/interfaces", text):
        _run(["rc-service", "networking", "restart"])


def _mounted(point):
    try:
        with open("/proc/mounts") as f:
            return any(line.split()[1] == point for line in f)
    except OSError:
        return False


def write_fstab(mounts):
    """mounts: list of {disk, mountpoint, fstype}. An empty disk gets a filesystem, a disk that
    already holds one is left alone. fstab entries use the filesystem UUID, because device
    names can change between boots."""
    for m in mounts:
        disk, point, fs = m["disk"], m["mountpoint"], m["fstype"]
        if not DISK.match(disk) or fs not in FS_TOOLS or not point.startswith("/"):
            sys.exit("bad mount entry: %r" % (m,))
        dev = "/dev/" + disk
        tool, package = FS_TOOLS[fs]
        if _run(["blkid", dev], check=False).returncode != 0:
            install_package(package)
            _run([tool, dev])
        uuid = _run(["blkid", "-s", "UUID", "-o", "value", dev], check=False).stdout.strip()
        source = "UUID=" + uuid if uuid else dev
        line = "%s %s %s defaults 0 2" % (source, point, fs)
        try:
            with open(FSTAB) as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            lines = []
        kept = [l for l in lines if len(l.split()) < 2 or l.split()[1] != point or l.lstrip().startswith("#")]
        _write_if_changed(FSTAB, "\n".join(kept + [line]) + "\n")
        if not DRY:
            os.makedirs(point, exist_ok=True)
        if not _mounted(point):
            _run(["mount", point])


# Kernel modules that k3s, kube-proxy and the CNI need. A missing one is skipped, because kernels
# differ: some build these in, and a module a kernel lacks is not an error.
K3S_MODULES = ["br_netfilter", "nf_conntrack", "nf_tables", "nft_compat", "nft_chain_nat", "nft_ct",
               "nft_masq", "nft_counter", "ip_tables", "iptable_nat", "xt_conntrack", "xt_comment",
               "xt_mark", "xt_MASQUERADE", "xt_nat", "vxlan"]


def _load_kernel_modules():
    """On a diskless node the modules sit in the modloop, which mounts late. Wait for it, then load."""
    moddir = "/lib/modules/" + os.uname().release
    for _ in range(60):
        if os.path.isdir(moddir):
            break
        time.sleep(1)
    print("+ modprobe " + " ".join(K3S_MODULES), flush=True)
    for name in K3S_MODULES:
        done = subprocess.run(["modprobe", name], capture_output=True, text=True)
        if done.returncode != 0:
            print("modprobe %s failed: %s" % (name, (done.stdout + done.stderr).strip()), flush=True)


def _agent_running():
    return "started" in _run(["rc-service", "k3s-agent", "status"], check=False).stdout


def _fs_type(path):
    while not os.path.exists(path):
        path = os.path.dirname(path)
    return _run(["stat", "-f", "-c", "%T", path], check=False).stdout.strip()


def join_k3s(server_url, token, node_name, labels, version=None, node_password=None):
    if not DRY and _run(["rc-service", "k3s-agent", "status"], check=False).returncode == 0:
        return
    if node_password and not DRY:
        os.makedirs("/etc/rancher/node", exist_ok=True)
        fd = os.open("/etc/rancher/node/password", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(node_password + "\n")
    if not DRY:
        _load_kernel_modules()
    script = "/tmp/k3s-install.sh"
    _run(["curl", "-sfL", "-o", script, "https://get.k3s.io"])
    # The token travels in the environment, so it never shows in the process list.
    env = dict(os.environ, K3S_URL=server_url, K3S_TOKEN=token)
    if version:
        env["INSTALL_K3S_VERSION"] = version
    argv = ["sh", script, "agent", "--node-name", node_name]
    # containerd's overlayfs snapshotter cannot sit on tmpfs or ramfs, the root of a diskless node.
    # The filesystem under the data directory decides, so a node with a disk mounted there keeps overlayfs.
    if _fs_type("/var/lib/rancher") in ("tmpfs", "ramfs"):
        argv += ["--snapshotter", "native"]
    for key, value in sorted(labels.items()):
        argv += ["--node-label", "%s=%s" % (key, value)]
    _run(argv, env=env)
    if DRY:
        return
    # The install script returns when the service starts, so wait until the agent registered. A
    # kube-proxy or CNI failure at start makes the agent exit, so restart it up to 3 times.
    log = "/var/log/k3s-agent.log"
    restarts = 0
    for _ in range(60):
        try:
            with open(log) as f:
                if "Successfully registered node" in f.read():
                    return
        except OSError:
            pass
        if not _agent_running() and restarts < 3:
            restarts += 1
            print("k3s-agent is not running, restart %d of 3" % restarts, flush=True)
            _load_kernel_modules()
            _run(["rc-service", "k3s-agent", "restart"], check=False)
        time.sleep(5)
    report = ""
    for cmd in (["rc-service", "k3s-agent", "status"], ["sh", "-c", "ls -la /var/log; grep -E 'level=(error|fatal)' /var/log/k3s-agent.log | tail -n 15"],
                ["sh", "-c", "grep -E 'output_log|error_log|command' /etc/init.d/k3s-agent"],
                ["sh", "-c", "uname -r; ls /lib/modules; mount | grep -i modloop; lsmod | head -n 20"],
                ["sh", "-c", "dmesg | tail -n 15"]):
        done = _run(cmd, check=False)
        report += "$ %s\n%s%s\n" % (" ".join(cmd), done.stdout, done.stderr)
    sys.exit("failed: k3s-agent did not register within 5 minutes\n" + report)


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
