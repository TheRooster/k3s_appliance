"""Reconciliation daemon (design doc 8.5). One process per app: python3 -m reconciler.daemon APP

Runs a pass at startup, on each NOTIFY for this app and node, and every
RECONCILE_INTERVAL seconds (default 300). Needs RECONCILER_DSN. Reads the node id from
NODE_ID_FILE (default /etc/k8s-appliance/node-id) for apps with per-node data.
"""
import json
import logging
import os
import select
import subprocess
import sys
import time

import psycopg2

from appliance_common import CONFIG_CHANNEL, node_id
from appliance_common.db import connect
from appliance_common.pipeline import digest, render
from reconciler.apps import APPS

log = logging.getLogger("reconciler")


def read_live(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def set_status(conn, app, node, version, status, applied_hash=None, message=None):
    """Write config_apply_status. On error, keep the hash of the config still installed.
    app_version tells the write path which template versions a node still runs."""
    with conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO config_apply_status
                 (app_name, node_id, app_version, applied_hash, applied_at, status, error_message)
               VALUES (%s, %s, %s, %s, now(), %s, %s)
               ON CONFLICT (app_name, node_id) DO UPDATE SET
                 app_version = EXCLUDED.app_version,
                 applied_hash = COALESCE(EXCLUDED.applied_hash, config_apply_status.applied_hash),
                 applied_at = now(), status = EXCLUDED.status,
                 error_message = EXCLUDED.error_message""",
            (app, node, version, applied_hash, status, message))


def status_row(conn, app, node):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT applied_hash, status, app_version FROM config_apply_status "
                    "WHERE app_name = %s AND node_id = %s", (app, node))
        return cur.fetchone()


def reconcile(conn, spec, node):
    """One check for (spec, scope). Returns a short result phrase for the log."""
    scope = node if spec.scope_is_node else "global"
    version = spec.version()
    if version is None:
        return "skipped, %s is not installed" % spec.binary

    with conn, conn.cursor() as cur:
        cur.execute("SELECT hash FROM config_rendered WHERE app_name = %s "
                    "AND app_version = %s AND scope = %s", (spec.name, version, scope))
        row = cur.fetchone()
    if row is None:
        set_status(conn, spec.name, node, version, "error",
                   message="no config_rendered row for %s %s scope %s" % (spec.name, version, scope))
        return "error, no rendered hash"
    want = row[0]

    live = read_live(spec.config_path)
    drift = False
    if want == spec.rejected():
        # This config cut the node off once. Wait for different data.
        have = status_row(conn, spec.name, node)
        if have is None or have[1] != "error":
            set_status(conn, spec.name, node, version, "error", message="config %s was rolled back, waiting for a change "
                       "of the data" % want[:12])
        return "skipped, rolled back earlier"
    if live is not None and digest(live) == want:
        drift = spec.drifted()
        if not drift:
            have = status_row(conn, spec.name, node)
            if have != (want, "ok", version):
                set_status(conn, spec.name, node, version, "ok", want)
            return "in sync"

    with conn, conn.cursor() as cur:
        cur.execute("SELECT data FROM config_data WHERE app_name = %s AND scope = %s",
                    (spec.name, scope))
        data = cur.fetchone()
        cur.execute("SELECT template FROM config_templates WHERE app_name = %s "
                    "AND app_version = %s", (spec.name, version))
        template = cur.fetchone()
    if data is None or template is None:
        set_status(conn, spec.name, node, version, "error", message="data or template row missing")
        return "error, data or template missing"

    try:
        text = render(template[0], data[0])
    except Exception as exc:
        set_status(conn, spec.name, node, version, "error", message="render failed: %s" % exc)
        return "error, render failed"

    # The temp file sits in the target directory, so os.replace is an atomic rename.
    directory = os.path.dirname(spec.config_path)
    tmp = os.path.join(directory, ".%s.new" % os.path.basename(spec.config_path))
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, spec.mode)
    ok, out = spec.validate(tmp)
    if not ok:
        os.unlink(tmp)
        set_status(conn, spec.name, node, version, "error", message=out)
        return "error, validation failed"

    guard = spec.guard(conn, node)
    if guard is not None:
        guard.probe()
    spec.begin(want, live)
    os.replace(tmp, spec.config_path)
    ok, out = spec.apply()
    if ok and guard is not None:
        ok, out = guard.confirm()
        if not ok:
            spec.reject(want)
            log.error("%s: %s", spec.name, out)
    if not ok:
        # Put the previous content back so the file matches the running service.
        if live is not None:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(live)
            os.replace(tmp, spec.config_path)
        else:
            os.unlink(spec.config_path)
        spec.abort()
        set_status(conn, spec.name, node, version, "error", message="apply failed: %s" % out)
        return "error, apply failed"
    spec.accepted(want)
    set_status(conn, spec.name, node, version, "ok", digest(text))
    return "applied again, the live rules had changed" if drift else "applied"


def attempt(conn, spec, node):
    """reconcile, with an error other than a database one written to the status row. Without the row
    the UI would show the status of the pass before."""
    try:
        return reconcile(conn, spec, node)
    except (OSError, subprocess.SubprocessError, StopIteration, ValueError, KeyError) as exc:
        log.exception("%s: pass failed", spec.name)
        have = status_row(conn, spec.name, node)
        set_status(conn, spec.name, node, have[2] if have else "unknown", "error", message="pass failed: %r" % exc)
        return "error, pass failed"


def wanted(spec, node, payload):
    try:
        msg = json.loads(payload)
    except ValueError:
        return True
    if msg.get("app") != spec.name:
        return False
    return msg.get("scope") in ("global", node)


def run(spec):
    interval = float(os.environ.get("RECONCILE_INTERVAL", "300"))
    node = node_id()
    # Before the database: an apply that never finished may be what keeps it unreachable.
    spec.recover()
    while True:
        try:
            conn = connect(os.environ["RECONCILER_DSN"])
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("LISTEN %s" % CONFIG_CHANNEL)
            log.info("connected, %s pass: %s", spec.name, attempt(conn, spec, node))
            deadline = time.monotonic() + interval
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    deadline = time.monotonic() + interval
                    log.info("timer pass: %s", attempt(conn, spec, node))
                    continue
                if select.select([conn], [], [], left)[0]:
                    conn.poll()
                    hit = False
                    while conn.notifies:
                        hit = wanted(spec, node, conn.notifies.pop(0).payload) or hit
                    if hit:
                        log.info("notify pass: %s", attempt(conn, spec, node))
        except psycopg2.Error as exc:
            log.warning("database error, retry in 5 s: %s", exc)
            time.sleep(5)


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    if len(sys.argv) != 2 or sys.argv[1] not in APPS:
        sys.exit("usage: python3 -m reconciler.daemon {%s}" % "|".join(APPS))
    run(APPS[sys.argv[1]])


if __name__ == "__main__":
    main()
