"""Copies node readiness from k3s into worker_nodes.k8s_ready. One process: python3 -m reconciler.node_sync

Every NODE_SYNC_INTERVAL seconds (default 30) it lists the k3s nodes that carry the label
appliance/node-id and writes each node's Ready condition. A worker that k3s does not list gets NULL.
A node with Ready status False or Unknown is written as FALSE. When the k3s API cannot be reached it changes nothing, so an API outage never marks workers down.
Each pass also deletes stale discovered nodes: no pre-config, unseen for 24 hours, and no current
Kea lease for the MAC. A real node waiting in discovery heartbeats, so only abandoned rows go.
An active worker that is not Ready for LOST_AFTER seconds (default 300) gets status 'lost', and a lost
worker that is Ready again gets 'active' (design doc 5.2). This step also waits while the API is down.
Needs NODE_SYNC_DSN, NODE_SYNC_TOKEN_FILE and NODE_SYNC_CA_FILE. Optional K3S_API (default
https://127.0.0.1:6443).
"""
import json
import logging
import os
import ssl
import time
import urllib.request

import psycopg2

from appliance_common.db import connect

log = logging.getLogger("node_sync")
LABEL = "appliance/node-id"


def read(path):
    with open(path) as f:
        return f.read().strip()


def k3s_nodes():
    """Return {node_id: ready} for each k3s node with the appliance label."""
    api = os.environ.get("K3S_API", "https://127.0.0.1:6443")
    req = urllib.request.Request(
        "%s/api/v1/nodes?labelSelector=%s" % (api, LABEL),
        headers={"Authorization": "Bearer " + read(os.environ["NODE_SYNC_TOKEN_FILE"])})
    ctx = ssl.create_default_context(cafile=os.environ["NODE_SYNC_CA_FILE"])
    with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
        items = json.load(resp)["items"]
    found = {}
    for item in items:
        node_id = item["metadata"]["labels"].get(LABEL)
        if not node_id:
            continue
        status = next((c["status"] for c in item["status"].get("conditions", []) if c["type"] == "Ready"), None)
        # A node that stopped reporting has status "Unknown". k3s still lists it, so it is not ready.
        # A node object with no Ready condition yet is new, and counts as not ready too.
        found[node_id] = status == "True"
    return found


def sync(conn, found):
    """Write found into worker_nodes. Returns the number of rows that changed."""
    changed = 0
    with conn, conn.cursor() as cur:
        for node_id, ready in found.items():
            cur.execute(
                """UPDATE worker_nodes SET k8s_ready = %s, k8s_ready_changed_at = now()
                   WHERE node_id = %s AND k8s_ready IS DISTINCT FROM %s""", (ready, node_id, ready))
            changed += cur.rowcount
        # Rows that have a value but are not in k3s any more (the node object is gone).
        cur.execute(
            """UPDATE worker_nodes SET k8s_ready = NULL, k8s_ready_changed_at = now()
               WHERE k8s_ready IS NOT NULL AND NOT (node_id::text = ANY(%s))""", (list(found),))
        changed += cur.rowcount
    return changed


def mark_lost(conn, after):
    """Move active workers not Ready for `after` seconds to lost, and Ready lost workers back.
    Returns (lost, back) lists of node ids."""
    with conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE worker_nodes SET status = 'lost', updated_at = now()
               WHERE status = 'active' AND k8s_ready IS NOT TRUE
                 AND COALESCE(k8s_ready_changed_at, updated_at) < now() - make_interval(secs => %s)
               RETURNING node_id::text""", (after,))
        lost = [r[0] for r in cur.fetchall()]
        cur.execute("""UPDATE worker_nodes SET status = 'active', updated_at = now()
                       WHERE status = 'lost' AND k8s_ready RETURNING node_id::text""")
        return lost, [r[0] for r in cur.fetchall()]


# Kept in step with the delete below.
STALE = """status = 'pre_config' AND pre_config IS NULL AND last_seen_at < now() - interval '24 hours'
           AND NOT EXISTS (SELECT 1 FROM lease4 l WHERE l.state = 0 AND l.expire > now()
                           AND l.hwaddr = decode(replace(current_mac::text, ':', ''), 'hex'))"""


def prune(conn):
    """Delete stale discovered nodes. Returns their MACs."""
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM worker_node_mac_history WHERE node_id IN (SELECT node_id FROM worker_nodes WHERE %s)"
                    % STALE)
        cur.execute("DELETE FROM worker_nodes WHERE %s RETURNING current_mac::text" % STALE)
        return [r[0] for r in cur.fetchall()]


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    interval = float(os.environ.get("NODE_SYNC_INTERVAL", "30"))
    lost_after = float(os.environ.get("LOST_AFTER", "300"))
    conn = None
    while True:
        try:
            found = k3s_nodes()
        except (OSError, ValueError, KeyError) as exc:
            log.warning("k3s API not usable, no change: %s", exc)
            found = None
        try:
            if conn is None or conn.closed:
                conn = connect(os.environ["NODE_SYNC_DSN"])
            if found is not None:
                n = sync(conn, found)
                if n:
                    log.info("%d worker row(s) changed, %d k3s node(s) seen", n, len(found))
                lost, back = mark_lost(conn, lost_after)
                if lost:
                    log.info("not Ready for %ds, now lost: %s", lost_after, ", ".join(lost))
                if back:
                    log.info("Ready again, now active: %s", ", ".join(back))
            gone = prune(conn)
            if gone:
                log.info("deleted %d stale discovered node(s): %s", len(gone), ", ".join(gone))
        except psycopg2.Error as exc:
            log.warning("database error, retry: %s", exc)
            conn = None
        time.sleep(interval)


if __name__ == "__main__":
    main()
