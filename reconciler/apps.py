"""Per-app behaviour for the reconciler (design doc 8.5 to 8.9).
Binary paths and versions come from the host at runtime."""
import os
import re
import shutil
import subprocess
import tempfile
import time

EXTRA_PATH = ["/usr/local/sbin", "/usr/sbin", "/sbin", "/usr/local/bin", "/usr/bin", "/bin"]
MANAGED_DIR = "/etc/k8s-appliance/managed"


def find_bin(name):
    found = shutil.which(name, path=os.pathsep.join(EXTRA_PATH + os.environ.get("PATH", "").split(os.pathsep)))
    return found


def run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, **kw)


def privileged(argv):
    """Run argv as root. The restricted account goes through sudo rules the installer writes."""
    return run(argv if os.geteuid() == 0 else ["sudo", "-n"] + argv)


def _version_of(binary, *flags):
    path = find_bin(binary)
    if not path:
        return None
    for flag in flags:
        out = run([path, flag])
        m = re.search(r"\d+(?:\.\d+)+", out.stdout + out.stderr)
        if m:
            return m.group(0)
    return None


def _result(proc):
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


class App:
    name = ""
    scope_is_node = False           # per-node data (keepalived) instead of 'global'
    binary = ""
    version_flags = ("-v",)
    config_path = ""
    mode = 0o644

    def version(self):
        return _version_of(self.binary, *self.version_flags)

    def validate(self, path):
        raise NotImplementedError

    def apply(self):
        """Make the running service use the new file. Return (ok, output)."""
        raise NotImplementedError

    # Rollback safety valve hooks (design doc 8.7). Only iptables has one.
    def rejected(self):
        """The hash of a config that was rolled back, which the reconciler skips."""
        return None

    def drifted(self):
        """True when the running service no longer matches the file."""
        return False

    def guard(self, conn, node):
        """An object with probe() and confirm(), or None."""
        return None

    def begin(self, want, previous):
        """Called before the new file replaces previous (None when there was no file)."""

    def abort(self):
        """The apply failed and the previous file is back."""

    def recover(self):
        """At start: undo an apply that began and never ended."""

    def accepted(self, want):
        pass

    def reject(self, want):
        pass


class Nginx(App):
    name, binary, version_flags = "nginx", "nginx", ("-v",)
    config_path = MANAGED_DIR + "/nginx-bootstrap-tokens.map"
    mode = 0o600                    # live bootstrap tokens

    def validate(self, path):
        # The rendered file is only the bootstrap-token map body (design doc 8.9).
        # Test it inside a minimal nginx config, which needs no root and no live files.
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "nginx.conf")
            with open(conf, "w") as f:
                f.write("pid %s/nginx.pid;\nerror_log stderr;\nevents {}\n"
                        "http {\n  map $uri $bootstrap_node {\n    default \"\";\n"
                        "    include %s;\n  }\n}\n" % (d, path))
            return _result(run([find_bin("nginx"), "-t", "-c", conf]))

    def apply(self):
        # A full -t first: the live config must still parse with the new include in place.
        ok, out = _result(privileged([find_bin("nginx"), "-t"]))
        if not ok:
            return False, out
        return _result(privileged([find_bin("systemctl"), "reload", "nginx"]))


BIND = re.compile(r"^\s*bind\s+(\S+):(\d+)\s*$", re.M)
LISTEN_WAIT = 5.0  # seconds that a new worker gets to bind its listeners


def wanted_binds(config):
    """The (address, port) pairs that a haproxy config binds, sorted."""
    return sorted({(a, int(p)) for a, p in BIND.findall(config)})


def bound_by(owner, ss_output):
    """The (address, port) pairs that a process called owner listens on, from `ss -Hltnp`."""
    found = set()
    for line in ss_output.splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[0] != "LISTEN" or '"%s"' % owner not in line:
            continue
        address, _, port = fields[3].rpartition(":")
        if port.isdigit():
            found.add((address.strip("[]"), int(port)))
    return found


class Haproxy(App):
    name, binary, version_flags = "haproxy", "haproxy", ("-v",)
    config_path = "/etc/haproxy/haproxy.cfg"

    def validate(self, path):
        return _result(run([find_bin("haproxy"), "-c", "-f", path]))

    def apply(self):
        # EL9's sample config binds port 5000, which the backend holds, so haproxy is still stopped
        # before the first apply there. reload-or-restart starts it, a plain reload fails.
        ok, out = _result(privileged([find_bin("systemctl"), "reload-or-restart", "haproxy"]))
        if not ok:
            return ok, out
        with open(self.config_path) as f:
            return self.listeners(wanted_binds(f.read()))

    def listeners(self, wanted):
        """A reload reports success when the new worker could not bind a port that another process holds. The old
        worker then keeps serving the old config. Read the listening sockets, so that case is an error (the
        reconciler puts the old file back and tries again on its next pass)."""
        ss = find_bin("ss")
        if ss is None or not wanted:
            return True, ""
        end = time.monotonic() + LISTEN_WAIT
        while True:
            done = privileged([ss, "-Hltnp"])
            missing = [w for w in wanted if w not in bound_by("haproxy", done.stdout)]
            if not missing or done.returncode != 0 or time.monotonic() >= end:
                break
            time.sleep(0.5)
        if done.returncode != 0 or not missing:
            return True, ""
        return False, "haproxy does not listen on %s" % ", ".join("%s:%d" % m for m in missing)


class Keepalived(App):
    name, binary, version_flags = "keepalived", "keepalived", ("-v", "--version")
    config_path = "/etc/keepalived/keepalived.conf"
    scope_is_node = True

    def validate(self, path):
        return _result(run([find_bin("keepalived"), "-t", "-f", path]))

    def apply(self):
        return _result(privileged([find_bin("systemctl"), "reload", "keepalived"]))


class Iptables(App):
    name, binary, version_flags = "iptables", "iptables-restore", ("-V", "--version")
    config_path = "/etc/k8s-appliance/iptables.rules"
    scope_is_node = True            # interface names can differ between admin nodes

    def validate(self, path):
        with open(path) as f:
            return _result(run([find_bin("iptables-restore"), "--test"], stdin=f))

    def apply(self):
        from reconciler.iptables_apply import apply
        return apply(self.config_path)

    def rejected(self):
        from reconciler import iptables_guard
        return iptables_guard.rejected()

    def drifted(self):
        from reconciler import iptables_guard
        return iptables_guard.drifted()

    def guard(self, conn, node):
        from reconciler import iptables_guard
        return iptables_guard.Guard(conn, node, os.environ["RECONCILER_DSN"])

    def begin(self, want, previous):
        from reconciler import iptables_guard
        iptables_guard.begin(want, previous)

    def abort(self):
        from reconciler import iptables_guard
        iptables_guard.end()

    def recover(self):
        from reconciler import iptables_guard
        iptables_guard.recover(self.config_path)

    def accepted(self, want):
        from reconciler import iptables_guard
        iptables_guard.accept()

    def reject(self, want):
        from reconciler import iptables_guard
        iptables_guard.reject(want)


APPS = {a.name: a for a in (Nginx(), Haproxy(), Keepalived(), Iptables())}
