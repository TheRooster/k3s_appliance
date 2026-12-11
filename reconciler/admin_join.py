"""Join controller service k8s-admin-join (join path plan J1). Runs as root on every admin node.

Waits for confirmed join requests whose controller is this node, and for requested node operations
(node_ops, deprovision plan D0) that any admin node may run: NOTIFY on channel admin_join from the
backend, plus a poll every ADMIN_JOIN_POLL seconds (default 30). One join or operation runs at a time
across all admin nodes. A transaction advisory lock serialises the claims, and the running item holds
a lease that a thread renews (LEASE_SECONDS). An item whose lease ran out is marked failed by the next
node that looks, and a node that cannot renew its own lease exits, so systemd stops its playbook. For a join it pins the new node's SSH host key, builds the inventory from
admin_nodes plus the new node, and runs site.yml on every admin node. Progress and the result go
back to admin_join_tokens or node_ops. Needs ADMIN_JOIN_DSN.
"""
import ipaddress
import json
import logging
import os
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time

import psycopg2

from reconciler.pipeline import update_config_data

CHANNEL = "admin_join"
NODE_ID_FILE = os.environ.get("NODE_ID_FILE", "/etc/k8s-appliance/node-id")
PLAY_INPUTS = os.environ.get("PLAY_INPUTS", "/var/lib/k8s-appliance/install/play-inputs.json")
SSH_KEY = os.environ.get("APPLIANCE_SSH_KEY", "/etc/k8s-appliance/secrets/appliance_ssh_key")
KNOWN_HOSTS = os.environ.get("ADMIN_JOIN_KNOWN_HOSTS", "/etc/k8s-appliance/admin-join/known_hosts")
LOG_DIR = os.environ.get("ADMIN_JOIN_LOG_DIR", "/var/log/k8s-admin-join")
# Inputs that differ per node. They go in the inventory, because extra vars override host vars.
PER_HOST = ("internal_ip", "internal_iface", "mode")

log = logging.getLogger("admin-join")


class Conn:
    """The service's database connection. It goes through the internal VIP, which moves with the
    Patroni leader, also during a removal this service runs. Each `with conn` block first checks
    the connection and reconnects for up to RECONNECT_SECONDS, so a moving VIP does not end the
    operation. Use as `with conn, conn.cursor() as cur`."""

    RECONNECT_SECONDS = 60

    def __init__(self, dsn):
        self.dsn = dsn
        self.c = psycopg2.connect(dsn, connect_timeout=5)

    def _ensure(self):
        end = time.monotonic() + self.RECONNECT_SECONDS
        while True:
            try:
                if self.c.closed:
                    self.c = psycopg2.connect(self.dsn, connect_timeout=5)
                with self.c.cursor() as cur:
                    cur.execute("SELECT 1")
                self.c.rollback()
                return
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
                if time.monotonic() > end:
                    raise
                log.warning("database connection lost, reconnecting: %s", str(exc).strip())
                try:
                    self.c.close()
                except psycopg2.Error:
                    pass
                time.sleep(2)

    def __enter__(self):
        self._ensure()
        return self.c.__enter__()

    def __exit__(self, *exc):
        return self.c.__exit__(*exc)

    def cursor(self):
        return self.c.cursor()

    def rollback(self):
        if not self.c.closed:
            self.c.rollback()


def node_id():
    with open(NODE_ID_FILE) as f:
        return f.read().strip()


def _update(cur, table, key, key_value, cols, holder):
    """holder: write only while the row is that node's running item. Returns the rows written."""
    sets = ", ".join("%s = %%s" % c for c in cols)
    sql = "UPDATE %s SET %s, updated_at = now() WHERE %s = %%s" % (table, sets, key)
    args = list(cols.values()) + [key_value]
    if holder is not None:
        sql += " AND state = 'running' AND controller = %s"
        args.append(holder)
    cur.execute(sql, args)
    return cur.rowcount


def set_row(conn, join_id, holder=None, **cols):
    with conn, conn.cursor() as cur:
        return _update(cur, "admin_join_tokens", "join_id", join_id, cols, holder)


def set_op(conn, op_id, holder=None, **cols):
    with conn, conn.cursor() as cur:
        return _update(cur, "node_ops", "op_id", op_id, cols, holder)


def fail_interrupted(conn, me):
    """A run that was going when this service stopped has no ansible-playbook behind it any more."""
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE admin_join_tokens SET state = 'failed', message = %s, updated_at = now() "
                    "WHERE controller = %s AND state = 'running' RETURNING join_id",
                    ("the join service restarted during the run, run the join command again", me))
        for (join_id,) in cur.fetchall():
            log.warning("join %d marked failed: interrupted", join_id)
        cur.execute("UPDATE node_ops SET state = 'failed', message = %s, updated_at = now() "
                    "WHERE controller = %s AND state = 'running' RETURNING op_id",
                    ("the join service restarted during the run, request the operation again", me))
        for (op_id,) in cur.fetchall():
            log.warning("op %d marked failed: interrupted", op_id)


# The running item's lease. The holder renews it every LEASE_SECONDS / 6 and exits when it has not
# renewed for LEASE_SECONDS * 5 / 6, before any other node can see the lease run out.
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "90"))
# Any constant shared by all admin nodes. Held for the length of one claim transaction.
CLAIM_LOCK = 0x61646d6a


def reap_expired(cur):
    """Mark running items whose lease ran out as failed. Their node died or lost the database."""
    cur.execute(
        """UPDATE admin_join_tokens SET state = 'failed', updated_at = now(), progress = 'finished',
                  message = 'the join service on ' || controller || ' stopped renewing its lease during the run, '
                            || 'last step: ' || coalesce(progress, 'none') || '. Check the new node, clean up the '
                            || 'join if needed, then run the join command again.'
           WHERE state = 'running' AND (lease_until IS NULL OR lease_until < now()) RETURNING join_id, controller""")
    for join_id, owner in cur.fetchall():
        log.warning("join %d marked failed: lease of %s ran out", join_id, owner)
    cur.execute(
        """UPDATE node_ops SET state = 'failed', updated_at = now(), progress = 'finished',
                  message = 'the join service on ' || controller || ' stopped renewing its lease during the run, '
                            || 'last step: ' || coalesce(progress, 'none') || '. Check the node state, then '
                            || 'request the operation again.'
           WHERE state = 'running' AND (lease_until IS NULL OR lease_until < now()) RETURNING op_id, controller""")
    for op_id, owner in cur.fetchall():
        log.warning("op %d marked failed: lease of %s ran out", op_id, owner)


def claim_next(conn, me):
    """Take the oldest item this node may run, if nothing runs anywhere. Returns ('join', row),
    ('op', row) or None. A join runs on the node that issued its token. An operation runs on any
    node except the one it removes. A join waits from its confirmation, an operation from its request."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (CLAIM_LOCK,))
        reap_expired(cur)
        cur.execute("SELECT EXISTS (SELECT 1 FROM admin_join_tokens WHERE state = 'running') "
                    "OR EXISTS (SELECT 1 FROM node_ops WHERE state = 'running')")
        if cur.fetchone()[0]:
            return None
        cur.execute(
            """SELECT kind, id FROM (
                 SELECT 'join' AS kind, join_id AS id, confirmed_at AS since FROM admin_join_tokens
                 WHERE state = 'confirmed' AND controller = %s
                 UNION ALL
                 SELECT 'op', o.op_id, o.created_at FROM node_ops o WHERE o.state = 'requested'
                   AND NOT (o.kind = 'remove_admin' AND o.target = %s)
                   AND NOT (o.kind = 'cleanup_join' AND EXISTS (SELECT 1 FROM admin_join_tokens j
                            WHERE j.join_id::text = o.target AND j.hostname = %s))
               ) q ORDER BY since, kind, id LIMIT 1""", (me, me, me))
        item = cur.fetchone()
        if item is None:
            return None
        lease = "now() + make_interval(secs => %d)" % LEASE_SECONDS
        if item[0] == "join":
            cur.execute(
                """UPDATE admin_join_tokens SET state = 'running', progress = 'starting', updated_at = now(),
                          lease_until = %s
                   WHERE join_id = %%s RETURNING join_id, hostname, host(address), internal_iface, ssh_host_key"""
                % lease, (item[1],))
        else:
            cur.execute(
                """UPDATE node_ops SET state = 'running', progress = 'starting', updated_at = now(),
                          controller = %%s, lease_until = %s
                   WHERE op_id = %%s RETURNING op_id, kind, target, force""" % lease, (me, item[1]))
        return item[0], cur.fetchone()


class Lease(threading.Thread):
    """Renews the lease of one running item on its own connection. When the row is no longer this
    node's running item, or no renewal worked for LEASE_SECONDS * 5 / 6, another node may take over,
    so the process exits at once and systemd stops the playbook and commands it started."""

    def __init__(self, dsn, table, key, item_id, me):
        super().__init__(daemon=True)
        self.dsn, self.table, self.key, self.item_id, self.me = dsn, table, key, item_id, me
        self.done = threading.Event()

    def run(self):
        last = time.monotonic()
        c = None
        while not self.done.wait(LEASE_SECONDS / 6):
            try:
                if c is None or c.closed:
                    c = psycopg2.connect(self.dsn, connect_timeout=5)
                with c, c.cursor() as cur:
                    cur.execute("UPDATE %s SET lease_until = now() + make_interval(secs => %%s) WHERE %s = %%s "
                                "AND state = 'running' AND controller = %%s AND lease_until > now() RETURNING 1"
                                % (self.table, self.key), (LEASE_SECONDS, self.item_id, self.me))
                    if cur.fetchone():
                        last = time.monotonic()
                        continue
                    # Not renewed. A row this node finished keeps an unexpired lease: the run is over.
                    cur.execute("SELECT state, controller, lease_until > now() FROM %s WHERE %s = %%s"
                                % (self.table, self.key), (self.item_id,))
                    state, owner, valid = cur.fetchone() or (None, None, False)
                if state != "running" and owner == self.me and valid:
                    break
                log.error("%s %d is no longer this node's running item (%s, lease %s), exiting to stop the run",
                          self.table, self.item_id, state, "valid" if valid else "expired")
                os._exit(3)
            except psycopg2.Error as exc:
                log.warning("lease of %s %d not renewed: %s", self.table, self.item_id, str(exc).strip())
                if c is not None:
                    c.close()
            if time.monotonic() - last > LEASE_SECONDS * 5 / 6:
                log.error("lease of %s %d not renewed for %d s, exiting to stop the run",
                          self.table, self.item_id, int(time.monotonic() - last))
                os._exit(3)
        if c is not None:
            c.close()

    def stop(self):
        self.done.set()
        self.join()


class OpFailed(Exception):
    pass


# Worker deprovision (deprovision plan D1).
NODE_LABEL = "appliance/node-id"
POWEROFF_IMAGE = os.environ.get("POWEROFF_IMAGE", "docker.io/library/busybox:stable")
DRAIN_TIMEOUT = int(os.environ.get("DRAIN_TIMEOUT", "300"))
POWEROFF_WAIT = int(os.environ.get("POWEROFF_WAIT", "300"))


def kubectl(*args, stdin=None, check=True, timeout=60):
    """Run k3s kubectl as root with the k3s admin kubeconfig. Returns stdout."""
    k3s = shutil.which("k3s") or "/usr/local/bin/k3s"
    proc = subprocess.run([k3s, "kubectl"] + list(args), input=stdin, capture_output=True, text=True,
                          timeout=timeout)
    if check and proc.returncode != 0:
        raise OpFailed("kubectl %s failed: %s" % (" ".join(args[:3]), (proc.stderr or proc.stdout).strip()[-800:]))
    return proc.stdout


def k8s_nodes(node_id):
    """Return {name: ready} for the k3s nodes that carry this worker's node-id label."""
    items = json.loads(kubectl("get", "nodes", "-l", "%s=%s" % (NODE_LABEL, node_id), "-o", "json"))["items"]
    return {i["metadata"]["name"]: any(c["type"] == "Ready" and c["status"] == "True"
                                       for c in i["status"].get("conditions", [])) for i in items}


def poweroff_job(name, node):
    """A Job pinned to the node (nodeName skips the scheduler, so the cordon does not stop it) that
    powers the host off from the host's own namespaces."""
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": name, "namespace": "kube-system", "labels": {"app": "appliance-poweroff"}},
        "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 600, "template": {"spec": {
            "nodeName": node, "hostPID": True, "restartPolicy": "Never",
            "tolerations": [{"operator": "Exists"}],
            "containers": [{"name": "poweroff", "image": POWEROFF_IMAGE,
                            "command": ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "poweroff"],
                            "securityContext": {"privileged": True}}]}}},
    }


def remove_worker(conn, me, op_id, node_id, force):
    """Drain, power off, then delete the k3s node, lease, tokens and rows. Every step may repeat."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM worker_nodes WHERE node_id::text = %s", (node_id,))
        row = cur.fetchone()
        cur.execute("SELECT mac::text FROM worker_node_mac_history WHERE node_id::text = %s "
                    "UNION SELECT current_mac::text FROM worker_nodes WHERE node_id::text = %s", (node_id, node_id))
        macs = [r[0] for r in cur.fetchall()]
    done = []
    for name, ready in k8s_nodes(node_id).items():
        set_op(conn, op_id, progress="draining %s" % name)
        kubectl("cordon", name)
        drain = subprocess.run([shutil.which("k3s") or "/usr/local/bin/k3s", "kubectl", "drain", name,
                                "--ignore-daemonsets", "--delete-emptydir-data", "--timeout=%ds" % DRAIN_TIMEOUT],
                               capture_output=True, text=True, timeout=DRAIN_TIMEOUT + 60)
        if drain.returncode != 0:
            # The worker stays in service: a drain that cannot finish leaves nothing changed.
            kubectl("uncordon", name, check=False)
            raise OpFailed("drain of %s did not finish, the node stays in service: %s"
                           % (name, (drain.stderr or drain.stdout).strip()[-800:]))
        job = "appliance-poweroff-%s" % node_id[:8]
        if ready:
            set_op(conn, op_id, progress="powering off %s" % name)
            kubectl("delete", "job", "-n", "kube-system", job, "--ignore-not-found")
            kubectl("apply", "-f", "-", stdin=json.dumps(poweroff_job(job, name)))
            end = time.monotonic() + POWEROFF_WAIT
            while k8s_nodes(node_id).get(name):
                if time.monotonic() > end:
                    raise OpFailed("%s still reports Ready %d s after the poweroff job started, see job %s "
                                   "in kube-system" % (name, POWEROFF_WAIT, job))
                time.sleep(5)
        set_op(conn, op_id, progress="deleting k3s node %s" % name)
        kubectl("delete", "job", "-n", "kube-system", job, "--ignore-not-found")
        kubectl("delete", "node", name, "--ignore-not-found")
        kubectl("delete", "secret", "-n", "kube-system", "%s.node-password.k3s" % name, "--ignore-not-found")
        done.append(name)
    # Bootstrap tokens live on the nginx allowlist (backend tokens.py, same data shape).
    def drop_tokens(data):
        kept = {t: n for t, n in data.get("tokens", {}).items() if n != node_id}
        return None if len(kept) == len(data.get("tokens", {})) else dict(data, tokens=kept)
    update_config_data(conn, "nginx", "global", drop_tokens)
    with conn, conn.cursor() as cur:
        for mac in macs:
            cur.execute("DELETE FROM lease4 WHERE hwaddr = decode(replace(%s, ':', ''), 'hex')", (mac,))
        cur.execute("DELETE FROM worker_node_mac_history WHERE node_id::text = %s", (node_id,))
        cur.execute("DELETE FROM worker_nodes WHERE node_id::text = %s", (node_id,))
    what = "worker %s removed" % node_id
    if row is None:
        what += " (its row was already gone)"
    return what + ("" if not done else ", k3s node %s powered off and deleted" % ", ".join(done))


def answers_ssh(ip, timeout=5):
    try:
        socket.create_connection((ip, 22), timeout=timeout).close()
        return True
    except OSError:
        return False


def other_work_running(conn, op_id=-1, join_id=-1):
    """Joins and ops running on any controller, other than the caller's own. Membership changes
    go one at a time."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT 'join ' || join_id FROM admin_join_tokens WHERE state = 'running' AND join_id <> %s "
                    "UNION ALL SELECT 'op ' || op_id FROM node_ops WHERE state = 'running' AND op_id <> %s",
                    (join_id, op_id))
        return [r[0] for r in cur.fetchall()]


def remove_admin(conn, me, op_id, target, force):
    """Remove an admin node (deprovision plan D2): node-side steps 1 to 6 with remove_admin.yml,
    then the database rows (step 7), then site.yml on the remaining nodes (step 8)."""
    nodes = admin_nodes(conn)
    row = next((n for n in nodes if n[0] == target), None)
    if row is None:
        raise OpFailed("%s is not an admin node" % target)
    if target == me:
        raise OpFailed("a node cannot run its own removal. Request it from another admin node.")
    if len(nodes) == 1:
        raise OpFailed("%s is the last admin node" % target)
    busy = other_work_running(conn, op_id=op_id)
    if busy:
        raise OpFailed("another membership change is running (%s). Request the removal again when it ends."
                       % ", ".join(busy))
    if force:
        return force_remove_admin(conn, me, op_id, nodes, row)
    if not answers_ssh(row[1]):
        raise OpFailed("%s does not answer on %s port 22. If it is dead, remove it with force." % (target, row[1]))
    down = etcd_unhealthy(next(n[1] for n in nodes if n[0] == me))
    if down:
        raise OpFailed("etcd refuses a membership change while a member is down: %s. Start that node, or "
                       "remove a dead node with force first. Nothing was changed." % ", ".join(down))
    return live_remove(conn, me, op_id, nodes, row)


def live_remove(conn, me, op_id, nodes, row):
    """Steps 1 to 6 on the target with remove_admin.yml, then steps 7 and 8. row is
    (node_id, internal_ip, internal_iface, vrrp_priority, ssh_host_key)."""
    target = row[0]
    with open(PLAY_INPUTS) as f:
        cidr = json.load(f)["internal_cidr"]
    vip = str(ipaddress.ip_network(cidr, strict=False).network_address + 1)
    me_row = next(n for n in nodes if n[0] == me)
    inventory, pins = build_inventory(me, [me_row, row])
    progress = lambda text: set_op(conn, op_id, progress=text)  # noqa: E731
    rc, log_path, report = run_playbook("remove_admin.yml", inventory, pins, "remove-%d" % op_id, progress,
                                        {"remove_target": target, "internal_vip": vip})
    if rc != 0:
        raise OpFailed("remove_admin.yml failed (exit %d), log %s on %s:\n%s" % (rc, log_path, me, report))
    return forget_admin(conn, me, op_id, nodes, target)


def forget_admin(conn, me, op_id, nodes, target):
    """Steps 7 and 8: delete the target's rows, then run site.yml on the remaining nodes, which
    rewrites their member lists."""
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM config_apply_status WHERE node_id = %s", (target,))
        cur.execute("DELETE FROM config_rendered WHERE scope = %s", (target,))
        cur.execute("DELETE FROM config_data WHERE scope = %s", (target,))
        cur.execute("DELETE FROM admin_nodes WHERE node_id = %s", (target,))
    remaining = [n for n in nodes if n[0] != target]
    inventory, pins = build_inventory(me, remaining)
    log.info("op %d: %s removed, running site.yml on %d nodes", op_id, target, len(remaining))
    rc, log_path, report = run_playbook("site.yml", inventory, pins, "remove-%d" % op_id,
                                        lambda text: set_op(conn, op_id, progress=text))
    if rc != 0:
        raise OpFailed("%s is removed, but site.yml on the remaining nodes failed (exit %d), log %s on %s. "
                       "Run install.sh on each remaining node:\n%s" % (target, rc, log_path, me, report))
    return "%s removed. Remaining admin nodes: %s" % (target, ", ".join(n[0] for n in remaining))


def etcdctl(my_ip, *args):
    env = dict(os.environ, ETCDCTL_API="3", ETCDCTL_CACERT=ETCD_PKI + "/ca.crt",
               ETCDCTL_CERT=ETCD_PKI + "/server.crt", ETCDCTL_KEY=ETCD_PKI + "/server.key",
               ETCDCTL_ENDPOINTS="https://%s:2379" % my_ip)
    proc = subprocess.run([shutil.which("etcdctl") or "etcdctl"] + list(args), capture_output=True, text=True,
                          env=env, timeout=60)
    if proc.returncode != 0:
        raise OpFailed("etcdctl %s failed: %s" % (" ".join(args[:2]), proc.stderr.strip()[-500:]))
    return proc.stdout


def force_remove_admin(conn, me, op_id, nodes, row):
    """Forced removal of a dead admin node (deprovision plan D3). Nothing runs on the target: the
    operator confirmed it is powered off. It leaves etcd and k3s, then steps 7 and 8 run. Patroni
    drops the dead member once its key expires. The node must be wiped before it is used again."""
    target, ip = row[0], row[1]
    if answers_ssh(ip):
        raise OpFailed("%s answers on %s port 22, so it is not dead. Remove it without force." % (target, ip))
    my_ip = next(n[1] for n in nodes if n[0] == me)
    members = json.loads(etcdctl(my_ip, "member", "list", "-w", "json"))["members"]
    peer = "https://%s:2380" % ip
    member = next((m for m in members if peer in m.get("peerURLs", [])), None)
    down = etcd_unhealthy(my_ip)
    voting = [m for m in members if not m.get("isLearner")]
    healthy = [m for m in voting if not any(u in down for u in m.get("clientURLs", []))]
    # A membership change needs a majority of the current voting members, so the dead one cannot vote.
    if member is not None and len(healthy) <= len(voting) // 2:
        raise OpFailed("only %d of %d etcd members are healthy, no majority to remove %s. Nothing was changed."
                       % (len(healthy), len(voting), target))
    others_down = [u for u in down if "https://%s:2379" % ip != u]
    if member is not None:
        set_op(conn, op_id, progress="removing %s from etcd" % target)
        etcdctl(my_ip, "member", "remove", "%x" % member["ID"])
    set_op(conn, op_id, progress="deleting k3s node %s" % target)
    kubectl("delete", "node", target, "--ignore-not-found")
    kubectl("delete", "secret", "-n", "kube-system", "%s.node-password.k3s" % target, "--ignore-not-found")
    message = forget_admin(conn, me, op_id, nodes, target)
    note = "" if not others_down else " Other etcd members are down too: %s." % ", ".join(others_down)
    return message + ". Wipe %s before it is used again.%s" % (target, note)


def cleanup_join(conn, me, op_id, target, force):
    """Clean up the node of a failed join (deprovision plan D4). A join that failed after the etcd
    promotion leaves the node in etcd, Patroni and k3s, with no admin_nodes row. The join row holds
    its address and host key, so the removal paths work on it: remove_admin.yml when it answers,
    the forced path when the operator confirmed it is powered off."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT hostname, host(address), internal_iface, ssh_host_key, state FROM admin_join_tokens "
                    "WHERE join_id = %s", (int(target),))
        join = cur.fetchone()
    if join is None or join[0] is None:
        raise OpFailed("join %s has no request from a node, so there is nothing to clean up" % target)
    hostname, address, iface, host_key, state = join
    if state != "failed":
        raise OpFailed("join %s is %s. Only a failed join is cleaned up." % (target, state))
    nodes = admin_nodes(conn)
    if hostname in [n[0] for n in nodes]:
        raise OpFailed("%s is an admin node. Remove it instead." % hostname)
    if hostname == me:
        raise OpFailed("a node cannot run its own cleanup")
    busy = other_work_running(conn, op_id=op_id)
    if busy:
        raise OpFailed("another membership change is running (%s). Request the cleanup again when it ends."
                       % ", ".join(busy))
    row = (hostname, address, iface, 0, host_key)
    if force:
        message = force_remove_admin(conn, me, op_id, nodes, row)
    elif not answers_ssh(address):
        raise OpFailed("%s does not answer on %s port 22. If it is gone, clean up with force." % (hostname, address))
    else:
        message = live_remove(conn, me, op_id, nodes, row)
    return "join %s: %s" % (target, message.replace("%s removed" % hostname, "half-joined %s removed" % hostname))


# kind -> function(conn, me, op_id, target, force) that returns the done message or raises OpFailed.
OP_HANDLERS = {"remove_worker": remove_worker, "remove_admin": remove_admin, "cleanup_join": cleanup_join}


def run_op(conn, me, row):
    op_id, kind, target, force = row
    handler = OP_HANDLERS.get(kind)
    if handler is None:
        raise OpFailed("operation %s is not implemented" % kind)
    log.info("op %d: %s %s%s", op_id, kind, target, " (force)" if force else "")
    message = handler(conn, me, op_id, target, force)
    set_op(conn, op_id, me, state="done", progress="finished", message=message)
    log.info("op %d: done", op_id)


def admin_nodes(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT node_id, host(internal_ip), internal_iface, vrrp_priority, ssh_host_key "
                    "FROM admin_nodes ORDER BY internal_ip")
        return cur.fetchall()


def joiner_priority(nodes):
    """Joiners take a lower VRRP priority than every existing member (design doc 4.3 step 7)."""
    return max(1, min(n[3] for n in nodes) - 10) if nodes else 150


def build_inventory(me, nodes, joiner=None, joiner_prio=None):
    """Return (inventory dict, known_hosts text). joiner is (hostname, address, iface, host_key),
    or None for a play over the admin nodes alone."""
    ssh = {"ansible_user": "root", "ansible_ssh_private_key_file": SSH_KEY,
           "ansible_ssh_common_args": "-o UserKnownHostsFile=%s -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes"
                                      % KNOWN_HOSTS}
    hosts, pins = {}, []
    for nid, ip, iface, prio, key in nodes:
        hv = {"internal_ip": ip, "internal_iface": iface, "mode": "bootstrap", "vrrp_priority": prio,
              "ansible_python_interpreter": "auto_silent"}
        if nid == me:
            hv["ansible_connection"] = "local"
        else:
            hv.update(ssh, ansible_host=ip)
            pins.append("%s %s" % (ip, key))
        hosts[nid] = hv
    if joiner:
        name, address, iface, key = joiner
        hosts[name] = dict(ssh, ansible_host=address, internal_ip=address, internal_iface=iface, mode="join",
                           vrrp_priority=joiner_prio, ansible_python_interpreter="auto_silent")
        pins.append("%s %s" % (address, key))
    # The roles create shared secrets and certificates on the controller and copy them from there.
    return {"all": {"hosts": hosts, "vars": {"join_controller": me}}}, "\n".join(pins) + "\n"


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


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def run_playbook(name, inventory, pins, log_name, progress, extra=None):
    """Run installer/ansible/<name> with the install inputs. Returns (exit code, log path, the
    fatal lines or the tail of the output). progress(text) gets the current task now and then."""
    with open(PLAY_INPUTS) as f:
        inputs = json.load(f)
    os.makedirs(os.path.dirname(KNOWN_HOSTS), mode=0o700, exist_ok=True)
    write_private(KNOWN_HOSTS, pins)
    os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
    log_path = os.path.join(LOG_DIR, "%s.log" % log_name)
    playbook = os.path.join(inputs["repo_dir"], "installer", "ansible", name)
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_RETRY_FILES_ENABLED="0", ANSIBLE_FORCE_COLOR="0")
    tail, errors = [], []
    with tempfile.TemporaryDirectory() as work:
        write_private(os.path.join(work, "inventory.json"), json.dumps(inventory))
        play_vars = {k: v for k, v in inputs.items() if k not in PER_HOST}
        play_vars.update(extra or {})
        write_private(os.path.join(work, "inputs.json"), json.dumps(play_vars))
        cmd = ["ansible-playbook", "-i", os.path.join(work, "inventory.json"), playbook,
               "-e", "@" + os.path.join(work, "inputs.json")]
        last_write = 0.0
        with open(log_path, "a") as out, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                          text=True, env=env) as proc:
            for line in proc.stdout:
                out.write(line)
                tail = (tail + [line.rstrip()])[-15:]
                # The error lines say why a host failed. The tail is mostly the recap of other hosts.
                if line.startswith(("fatal:", "failed:")) and len(errors) < 10:
                    errors.append(line.rstrip()[:500])
                if line.startswith(("TASK [", "PLAY [")) and time.monotonic() - last_write > 3:
                    progress(line.strip(" *\n")[:200])
                    last_write = time.monotonic()
            rc = proc.wait()
    return rc, log_path, "\n".join(errors or tail)


def run_join(conn, me, row):
    join_id, hostname, address, iface, host_key = row
    nodes = admin_nodes(conn)
    down = etcd_unhealthy(next(n[1] for n in nodes if n[0] == me))
    if down:
        set_row(conn, join_id, me, state="failed", progress="finished",
                message="etcd refuses a new member while a member is down: %s. Start that admin node, or "
                        "remove it if it is dead, then run the join command again. Nothing was changed."
                        % ", ".join(down))
        log.warning("join %d: refused, etcd members down: %s", join_id, down)
        return
    busy = other_work_running(conn, join_id=join_id)
    if busy:
        set_row(conn, join_id, me, state="failed", progress="finished",
                message="another membership change is running (%s). Run the join command again when it ends."
                        % ", ".join(busy))
        return
    prio = joiner_priority(nodes)
    inventory, pins = build_inventory(me, nodes, (hostname, address, iface, host_key), prio)
    log.info("join %d: %s at %s, running site.yml on %d nodes", join_id, hostname, address, len(nodes) + 1)
    rc, log_path, report = run_playbook("site.yml", inventory, pins, "join-%d" % join_id,
                                        lambda text: set_row(conn, join_id, progress=text))
    if rc == 0:
        # One transaction: the member row exists only if this node still held the join.
        with conn, conn.cursor() as cur:
            done = {"state": "done", "progress": "finished", "message": "%s joined" % hostname}
            if not _update(cur, "admin_join_tokens", "join_id", join_id, done, me):
                log.error("join %d: another node took over, %s is not recorded", join_id, hostname)
                return
            cur.execute("INSERT INTO admin_nodes (node_id, hostname, internal_ip, internal_iface, vrrp_priority, "
                        "ssh_host_key) VALUES (%s, %s, %s, %s, %s, %s)",
                        (hostname, hostname, address, iface, prio, host_key))
        log.info("join %d: done", join_id)
    else:
        set_row(conn, join_id, me, state="failed", progress="finished",
                message="site.yml failed (exit %d), log %s on %s:\n%s" % (rc, log_path, me, report))
        log.warning("join %d: failed, exit %d, log %s", join_id, rc, log_path)


def drain(conn, me):
    while True:
        item = claim_next(conn, me)
        if item is None:
            return
        kind, row = item
        item_id = row[0]
        if kind == "join":
            lease = Lease(conn.dsn, "admin_join_tokens", "join_id", item_id, me)
            lease.start()
            try:
                run_join(conn, me, row)
            except (OSError, ValueError, KeyError) as exc:
                set_row(conn, item_id, me, state="failed", progress="finished", message="join service error: %s" % exc)
                log.exception("join %d: service error", item_id)
            finally:
                lease.stop()
        else:
            lease = Lease(conn.dsn, "node_ops", "op_id", item_id, me)
            lease.start()
            try:
                run_op(conn, me, row)
            except OpFailed as exc:
                set_op(conn, item_id, me, state="failed", progress="finished", message=str(exc))
                log.warning("op %d: failed: %s", item_id, exc)
            except psycopg2.Error as exc:
                # An SQL error inside the op fails the op. A lost connection makes set_op raise too,
                # and the reconnect then marks the op interrupted.
                conn.rollback()
                set_op(conn, item_id, me, state="failed", progress="finished", message="database error: %s" % exc)
                log.warning("op %d: database error: %s", item_id, exc)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                set_op(conn, item_id, me, state="failed", progress="finished", message="join service error: %s" % exc)
                log.exception("op %d: service error", item_id)
            finally:
                lease.stop()
        # Wake the other nodes: the next item may be theirs.
        with conn, conn.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, '')", (CHANNEL,))


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    poll = float(os.environ.get("ADMIN_JOIN_POLL", "30"))
    me = node_id()
    while True:
        try:
            conn = Conn(os.environ["ADMIN_JOIN_DSN"])
            listen = psycopg2.connect(os.environ["ADMIN_JOIN_DSN"], connect_timeout=5)
            listen.autocommit = True
            with listen.cursor() as cur:
                cur.execute("LISTEN %s" % CHANNEL)
            log.info("connected, controller %s", me)
            fail_interrupted(conn, me)
            while True:
                drain(conn, me)
                if select.select([listen], [], [], poll)[0]:
                    listen.poll()
                    listen.notifies.clear()
        except psycopg2.Error as exc:
            log.warning("database error, retry in 5 s: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
