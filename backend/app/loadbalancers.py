"""Read-only view of the load balancers (feature roadmap 5, specs/workloads-lb-plan.md step L7). The controller
k8s-lb-controller writes lb_services and lb_listeners. The dashboard shows them in the rows of
the apps. Every route needs a session."""
from flask import Blueprint, jsonify

from .db import get_db
from .permissions import requires

bp = Blueprint("loadbalancers", __name__, url_prefix="/api/load-balancers")


@bp.get("")
@requires("LoadBalancer", "read")
def list_load_balancers():
    """Every LoadBalancer Service that the controller has seen, with its listeners, and the last haproxy apply
    result of each admin node."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT namespace, name, app, state, reason, message, address, updated_at FROM lb_services "
                    "ORDER BY namespace, name")
        services = [{"namespace": r[0], "name": r[1], "app": r[2], "state": r[3], "reason": r[4], "message": r[5],
                     "address": r[6], "updated_at": r[7].isoformat(), "listeners": []} for r in cur.fetchall()]
        by_key = {(s["namespace"], s["name"]): s for s in services}
        cur.execute("SELECT namespace, name, address, port, node_port FROM lb_listeners ORDER BY address, port")
        for r in cur.fetchall():
            by_key[(r[0], r[1])]["listeners"].append({"address": r[2], "port": r[3], "node_port": r[4]})
        cur.execute("SELECT node_id, status, applied_at, error_message FROM config_apply_status "
                    "WHERE app_name = 'haproxy' ORDER BY node_id")
        haproxy = [{"node": r[0], "status": r[1], "applied_at": r[2].isoformat() if r[2] else None, "error": r[3]}
                   for r in cur.fetchall()]
    return jsonify(services=services, haproxy=haproxy)
