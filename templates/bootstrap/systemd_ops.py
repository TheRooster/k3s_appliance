"""Operation library for workers that boot an operator image with systemd (specs/worker-images-plan.md). The
backend appends this file to common_ops.py, so it has no imports. The image contract puts every tool in the image,
so install_package installs nothing: it stops the script with a clear message when the image lacks the tool."""
# ruff: noqa: F821

# The command that each package the common operations ask for must provide.
PACKAGE_COMMANDS = {"e2fsprogs": "mkfs.ext4", "xfsprogs": "mkfs.xfs", "mdadm": "mdadm", "lvm2": "vgchange"}
DATA_DIR = "/var/lib/rancher"
# Filesystems that hold the root of a diskless node: the overlay of the image on RAM, or RAM itself.
RAM_FS = ("overlayfs", "overlay", "tmpfs", "ramfs")


def install_package(name):
    import shutil
    command = PACKAGE_COMMANDS.get(name, name)
    if DRY or shutil.which(command):
        return
    sys.exit("failed: the image has no %s (package %s). Add it to the image and upload a new version" % (command, name))


def _settle_devices():
    _run(["udevadm", "settle", "--timeout=30"], check=False)


def _wait_for_modules():
    """The modules are in the root image, so they are there before this script runs."""


def _selinux():
    return os.path.exists("/sys/fs/selinux/enforce")


def set_hostname(name):
    """Replaces the common set_hostname, because some images (Arch) have no hostname command."""
    if not NAME.match(name):
        sys.exit("bad hostname: %r" % name)
    _write_if_changed("/etc/hostname", name + "\n")
    print("+ hostname " + name, flush=True)
    if not DRY:
        with open("/proc/sys/kernel/hostname", "w") as f:
            f.write(name)


def configure_network(mode="dhcp", iface=None):
    """The image brings up DHCP before the hook runs. This waits up to 60 s for the default route."""
    if mode != "dhcp":
        sys.exit("only dhcp is supported")
    if DRY:
        return
    for _ in range(60):
        if _run(["ip", "-o", "route", "show", "default"], check=False).stdout.strip():
            return
        time.sleep(1)
    sys.exit("failed: the image brought up no default route within 60 s")


def _agent_active():
    return _run(["systemctl", "is-active", "--quiet", "k3s-agent"], check=False).returncode == 0


def _agent_stopped():
    """True when the agent failed or exited. A starting agent reports activating and is left alone."""
    state = _run(["systemctl", "is-active", "k3s-agent"], check=False).stdout.strip()
    return state in ("failed", "inactive")


def _registered():
    out = _run(["journalctl", "-u", "k3s-agent", "-o", "cat", "--no-pager"], check=False).stdout
    return "Successfully registered node" in out


def join_k3s(server_url, token, node_name, labels, version=None, node_password=None):
    if not DRY and _agent_active():
        return
    if node_password and not DRY:
        os.makedirs("/etc/rancher/node", exist_ok=True)
        fd = os.open("/etc/rancher/node/password", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(node_password + "\n")
    if not DRY:
        _load_kernel_modules()
    # The overlay of a root image has as much space as the image's initramfs gives it (781 MB on Rocky). A data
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
    # k3s-selinux with yum, which the image may lack. The contract puts k3s-selinux in the image instead.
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
    # The binary lands in /usr/local/bin with the label of the overlay. It needs its policy label before it starts.
    if _selinux():
        _run(["restorecon", "-v", "/usr/local/bin/k3s"])
    _run(["systemctl", "start", "--no-block", "k3s-agent"])
    if DRY:
        return
    # A kube-proxy or CNI failure at start makes the agent exit, so restart it up to 3 times.
    restarts = 0
    for _ in range(60):
        if _registered():
            return
        if _agent_stopped() and restarts < 3:
            restarts += 1
            print("k3s-agent is not running, restart %d of 3" % restarts, flush=True)
            _load_kernel_modules()
            _run(["systemctl", "restart", "--no-block", "k3s-agent"], check=False)
        time.sleep(5)
    report = ""
    for cmd in (["systemctl", "status", "--no-pager", "k3s-agent"],
                ["journalctl", "-u", "k3s-agent", "-o", "cat", "--no-pager", "-n", "30"],
                ["sh", "-c", "uname -r; findmnt %s; lsmod | head -n 20" % DATA_DIR],
                ["sh", "-c", "dmesg | tail -n 15"]):
        done = _run(cmd, check=False)
        report += "$ %s\n%s%s\n" % (" ".join(cmd), done.stdout, done.stderr)
    sys.exit("failed: k3s-agent did not register within 5 minutes\n" + report)
