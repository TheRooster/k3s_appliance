"""etcdctl calls with this node's server certificate."""
import json
import os
import shutil
import subprocess

from .errors import OpFailed


def etcdctl(my_ip, *args):
    env = dict(os.environ, ETCDCTL_API="3", ETCDCTL_CACERT=ETCD_PKI + "/ca.crt",
               ETCDCTL_CERT=ETCD_PKI + "/server.crt", ETCDCTL_KEY=ETCD_PKI + "/server.key",
               ETCDCTL_ENDPOINTS="https://%s:2379" % my_ip)
    proc = subprocess.run([shutil.which("etcdctl") or "etcdctl"] + list(args), capture_output=True, text=True,
                          env=env, timeout=60)
    if proc.returncode != 0:
        raise OpFailed("etcdctl %s failed: %s" % (" ".join(args[:2]), proc.stderr.strip()[-500:]))
    return proc.stdout


ETCD_PKI = os.environ.get("ETCD_PKI", "/etc/etcd/pki")


def etcd_unhealthy(my_ip):
    """Return the etcd endpoints that fail a health check. etcd refuses a new member while any
    member is down, so a join checks this before it changes anything."""
    env = dict(os.environ, ETCDCTL_API="3", ETCDCTL_CACERT=ETCD_PKI + "/ca.crt",
               ETCDCTL_CERT=ETCD_PKI + "/server.crt", ETCDCTL_KEY=ETCD_PKI + "/server.key",
               ETCDCTL_ENDPOINTS="https://%s:2379" % my_ip)
    proc = subprocess.run([shutil.which("etcdctl") or "etcdctl", "endpoint", "health", "--cluster", "-w", "json"],
                          capture_output=True, text=True, env=env, timeout=60)
    try:
        return [h["endpoint"] for h in json.loads(proc.stdout) if not h.get("health")]
    except ValueError:
        return ["etcd health check failed: %s" % (proc.stderr.strip()[-300:] or "no output")]
