"""Read-only status for the dashboard. Every route needs a session, like the rest of /api."""
from flask import Blueprint, jsonify

from .db import get_db

bp = Blueprint("status", __name__, url_prefix="/api/status")


@bp.get("")
def status():
    """Node and manifest counts per pool, the manifests of the whole cluster, and the last result of each config
    reconciler on each admin node."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT p.name, (SELECT count(*) FROM worker_nodes w WHERE w.pool = p.name), "
                    "(SELECT count(*) FROM manifests m WHERE m.pool = p.name) FROM node_pools p ORDER BY p.name")
        pools = [{"name": r[0], "nodes": r[1], "manifests": r[2]} for r in cur.fetchall()]
        cur.execute("SELECT count(*) FROM manifests WHERE pool IS NULL")
        cluster_manifests = cur.fetchone()[0]
        cur.execute("SELECT app_name, node_id, status, applied_at, error_message FROM config_apply_status "
                    "ORDER BY app_name, node_id")
        reconcilers = [{"app": r[0], "node": r[1], "status": r[2],
                        "applied_at": r[3].isoformat() if r[3] else None, "error": r[4]} for r in cur.fetchall()]
    return jsonify(pools=pools, cluster_manifests=cluster_manifests, reconcilers=reconcilers)
