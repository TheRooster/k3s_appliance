"""Rollback safety valve for iptables (design doc 8.7).

Before an apply, probe() records which paths answer:
  db       a new connection to Postgres through the DSN, then SELECT 1
  out      TCP from this node to ports 2379 and 2380 of each other admin node
  in       one other admin node, reached over SSH with the appliance key, opens TCP to this
           node's internal address on each port of PORTS_IN
After the apply, confirm() repeats the probes for up to CONFIRM_SECONDS. A path that answered
before and fails now restores the iptables-save copy taken before the apply. A path that was
already down does not count.

State in STATE_DIR (local disk, readable without the database):
  pre.rules   iptables-save output from before the last apply
  rejected    the config hash that was rolled back; the reconciler skips it until the data changes
  kernel      hash of the kernel's APPL- rules after the last apply; a different hash means
              someone changed the live rules, and the reconciler applies the file again
  pending     the config hash being applied, there from before the apply until it ends
  pre.file    the rules file from before that apply, absent when there was none
"""
import hashlib
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time

import psycopg2

from appliance_common.db import connect
from reconciler.apps import find_bin, run

STATE_DIR = os.environ.get("IPTABLES_STATE_DIR", "/var/lib/k8s-appliance/iptables")
SSH_KEY = os.environ.get("APPLIANCE_SSH_KEY", "/etc/k8s-appliance/secrets/appliance_ssh_key")
PORTS_OUT = (2379, 2380)
PORTS_IN = (22, 2379, 2380, 5432, 8008, 6443, 80)
CONFIRM_SECONDS = 15
COUNTERS = re.compile(r"\[\d+:\d+\]")
log = logging.getLogger("iptables_guard")


def _path(name):
    return os.path.join(STATE_DIR, name)


def _read(name):
    try:
        with open(_path(name)) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def _write(name, text):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    tmp = _path("." + name)
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, _path(name))


def _clear(name):
    try:
        os.unlink(_path(name))
    except FileNotFoundError:
        pass


def rejected():
    return _read("rejected")


def kernel_hash():
    """Hash of the live APPL- rules and hooks, counters removed."""
    out = run([find_bin("iptables-save")]).stdout
    lines = [COUNTERS.sub("", line) for line in out.splitlines() if line.startswith("*") or "APPL-" in line]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def drifted():
    """True when the live APPL- rules differ from the ones the last apply left. With no record
    yet, the file is applied once to make one."""
    want = _read("kernel")
    return want is None or want != kernel_hash()


def record_kernel():
    _write("kernel", kernel_hash())


def _tcp(ip, port):
    try:
        with socket.create_connection((ip, port), timeout=2):
            return True
    except OSError:
        return False


def _db(dsn):
    try:
        conn = connect(dsn, timeout=3)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            return True
        finally:
            conn.close()
    except psycopg2.Error:
        return False


def _restore():
    with open(_path("pre.rules")) as f:
        return run([find_bin("iptables-restore")], stdin=f)


class Guard:
    def __init__(self, conn, node, dsn):
        self.dsn, self.peers, self.me = dsn, [], None
        with conn.cursor() as cur:
            cur.execute("SELECT node_id, host(internal_ip), ssh_host_key FROM admin_nodes ORDER BY internal_ip")
            for nid, ip, key in cur.fetchall():
                if nid == node:
                    self.me = ip
                else:
                    self.peers.append((nid, ip, key))
        self.helper = None      # the peer that probes this node from outside
        self.before = set()

    def _inbound(self, ports):
        """Ask the helper peer which of ports on this node it can open. Returns a set of 'in:<port>'."""
        if not self.helper or not self.me or not ports:
            return set()
        nid, ip, key = self.helper
        with tempfile.NamedTemporaryFile("w", prefix="known_hosts.", dir=STATE_DIR, delete=False) as kh:
            kh.write("%s %s\n" % (ip, key))
        script = "for p in %s; do timeout 2 bash -c \"</dev/tcp/%s/$p\" 2>/dev/null && echo $p; done" % (
            " ".join(str(p) for p in ports), self.me)
        try:
            proc = subprocess.run(
                ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "-o", "IdentitiesOnly=yes",
                 "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + kh.name, "root@" + ip, script],
                capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            return set()
        finally:
            os.unlink(kh.name)
        if proc.returncode not in (0, 1):
            return set()
        return {"in:" + p for p in proc.stdout.split() if p.isdigit()}

    def _paths(self, only=None):
        """The paths that answer now, out of only (or all of them)."""
        def want(p):
            return only is None or p in only
        ok = set()
        if want("db") and _db(self.dsn):
            ok.add("db")
        for nid, ip, _ in self.peers:
            for port in PORTS_OUT:
                p = "out:%s:%d" % (nid, port)
                if want(p) and _tcp(ip, port):
                    ok.add(p)
        ports = [p for p in PORTS_IN if want("in:%d" % p)]
        ok |= self._inbound(ports)
        return ok

    def probe(self):
        """Before the apply: save the live rules and record which paths answer."""
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        saved = run([find_bin("iptables-save")])
        if saved.returncode != 0:
            raise RuntimeError("iptables-save failed: %s" % saved.stderr.strip())
        _write("pre.rules", saved.stdout)
        # The first peer that answers on SSH probes this node from outside.
        for peer in self.peers:
            if _tcp(peer[1], 22):
                self.helper = peer
                if self._inbound([22]):
                    break
                self.helper = None
        self.before = self._paths()
        log.info("before the apply, inbound probe through %s, answering: %s",
                 self.helper[0] if self.helper else "no peer", ", ".join(sorted(self.before)) or "nothing")

    def confirm(self):
        """After the apply. Returns (True, '') or (False, reason) after a rollback."""
        end = time.monotonic() + CONFIRM_SECONDS
        while True:
            lost = self.before - self._paths(self.before)
            if not lost:
                return True, ""
            if time.monotonic() > end:
                break
            time.sleep(2)
        proc = _restore()
        restored = "restored the rules from before the apply" if proc.returncode == 0 else \
            "restoring the rules from before the apply FAILED (%s), use the console" % proc.stderr.strip()
        return False, "rolled back: %s stopped answering after the apply; %s" % (", ".join(sorted(lost)), restored)


def begin(want, previous):
    """Record on disk that an apply is under way, so a restart can undo it."""
    if previous is None:
        _clear("pre.file")
    else:
        _write("pre.file", previous)
    _write("pending", want)


def end():
    _clear("pending")


def recover(config_path):
    """Undo an apply that never ended (crash, kill, power loss): the rules are unconfirmed."""
    want = _read("pending")
    if want is None:
        return
    proc = _restore()
    if proc.returncode != 0:
        raise RuntimeError("cannot restore the rules from before an unfinished apply: %s" % proc.stderr.strip())
    try:
        shutil.move(_path("pre.file"), config_path)     # read at boot, so it must not keep the bad rules
    except FileNotFoundError:
        if os.path.exists(config_path):
            os.unlink(config_path)
    reject(want)
    end()
    log.error("an apply of config %s did not finish, restored the rules from before it", want[:12])


def reject(want):
    _write("rejected", want)
    _clear("pending")


def accept():
    _clear("rejected")
    record_kernel()
    _clear("pending")
