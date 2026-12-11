"""Claims, leases and state writes of joins and node operations."""
import logging
import os
import threading
import time

import psycopg2

from appliance_common.db import connect

log = logging.getLogger("admin-join")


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
                    c = connect(self.dsn)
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


def other_work_running(conn, op_id=-1, join_id=-1):
    """Joins and ops running on any controller, other than the caller's own. Membership changes
    go one at a time."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT 'join ' || join_id FROM admin_join_tokens WHERE state = 'running' AND join_id <> %s "
                    "UNION ALL SELECT 'op ' || op_id FROM node_ops WHERE state = 'running' AND op_id <> %s",
                    (join_id, op_id))
        return [r[0] for r in cur.fetchall()]
