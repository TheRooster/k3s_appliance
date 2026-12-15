"""Operation library for Alpine workers. The backend appends this file to common_ops.py, so it has no
imports. common_ops.py calls install_package, _wait_for_modules and _settle_devices, and each OS file must
define them."""
# ruff: noqa: F821


def install_package(name):
    if not PACKAGE.match(name):
        sys.exit("bad package name: %r" % name)
    if not DRY and _run(["apk", "info", "-e", name], check=False).returncode == 0:
        return
    _run(["apk", "add", "--no-cache", name])


def _settle_devices():
    _run(["mdev", "-s"], check=False)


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


# Kernel modules that k3s, kube-proxy and the CNI need. A missing one is skipped, because kernels
# differ: some build these in, and a module a kernel lacks is not an error.
K3S_MODULES = ["br_netfilter", "nf_conntrack", "nf_tables", "nft_compat", "nft_chain_nat", "nft_ct",
               "nft_masq", "nft_counter", "ip_tables", "iptable_nat", "xt_conntrack", "xt_comment",
               "xt_mark", "xt_MASQUERADE", "xt_nat", "vxlan"]


def _wait_for_modules():
    """On a diskless node the modules sit in the modloop, which mounts late. Wait for it."""
    if DRY:
        return
    moddir = "/lib/modules/" + os.uname().release
    for _ in range(60):
        if os.path.isdir(moddir):
            break
        time.sleep(1)


def _load_kernel_modules():
    _wait_for_modules()
    print("+ modprobe " + " ".join(K3S_MODULES), flush=True)
    for name in K3S_MODULES:
        done = subprocess.run(["modprobe", name], capture_output=True, text=True)
        if done.returncode != 0:
            print("modprobe %s failed: %s" % (name, (done.stdout + done.stderr).strip()), flush=True)


def _agent_running():
    return "started" in _run(["rc-service", "k3s-agent", "status"], check=False).stdout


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
