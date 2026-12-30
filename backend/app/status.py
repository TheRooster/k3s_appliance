"""Read-only status for the dashboard. Every route needs a session, like the rest of /api."""
import json
import urllib.request

from flask import Blueprint, current_app, jsonify

from appliance_common import node_id

from .db import get_db
from .permissions import requires

bp = Blueprint("status", __name__, url_prefix="/api/status")


PATRONI_TIMEOUT = 1


def fetch_members(ip):
    """The members that the Patroni REST API of one admin node lists. Its GET routes need no password."""
    with urllib.request.urlopen("http://%s:8008/cluster" % ip, timeout=PATRONI_TIMEOUT) as resp:
        return json.load(resp)["members"]


def database_members(addresses):
    """{node: {"role", "state"}} from the first address that answers, or None when none does. Patroni names a
    member by its hostname, which is the node id."""
    for ip in addresses:
        try:
            return {m["name"]: {"role": m.get("role"), "state": m.get("state")} for m in fetch_members(ip)}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def vip_holders(serving_node, members):
    """The node that holds each shared address, or None when it is not known. nginx serves the UI on the external
    VIP alone and passes it to the backend of its own node, so the node that answers holds that VIP. keepalived
    keeps the internal VIP on the Patroni leader."""
    leaders = [name for name, m in (members or {}).items() if m["role"] in ("leader", "master", "primary")]
    return {"external": serving_node, "internal": leaders[0] if len(leaders) == 1 else None}


def serving_node():
    try:
        return node_id(current_app.config["NODE_ID_FILE"])
    except OSError:
        return None


@bp.get("")
@requires("Status", "read")
def status():
    """Node and app counts per pool, the apps of the whole cluster, the last result of each config reconciler on
    each admin node, the state of the services and the database of each admin node, and the holders of the shared
    addresses."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT p.name, (SELECT count(*) FROM worker_nodes w WHERE w.pool = p.name), "
                    "(SELECT count(*) FROM apps a WHERE a.pool = p.name) FROM node_pools p ORDER BY p.name")
        pools = [{"name": r[0], "nodes": r[1], "apps": r[2]} for r in cur.fetchall()]
        cur.execute("SELECT count(*) FROM apps WHERE pool IS NULL")
        cluster_apps = cur.fetchone()[0]
        cur.execute("SELECT app_name, node_id, status, applied_at, error_message FROM config_apply_status "
                    "ORDER BY app_name, node_id")
        reconcilers = [{"app": r[0], "node": r[1], "status": r[2],
                        "applied_at": r[3].isoformat() if r[3] else None, "error": r[4]} for r in cur.fetchall()]
        cur.execute("SELECT node_id, service, state, checked_at, valid_until > now(), detail FROM admin_services")
        services = {}
        for node, service, state, checked_at, fresh, detail in cur.fetchall():
            services.setdefault(node, {})[service] = {"state": state, "checked_at": checked_at.isoformat(),
                                                      "fresh": fresh, "detail": detail}
        cur.execute("SELECT host(internal_ip) FROM admin_nodes ORDER BY internal_ip")
        addresses = [r[0] for r in cur.fetchall()]
    # This node first. Another one answers when Patroni is down here.
    addresses.sort(key=lambda ip: ip != current_app.config["INTERNAL_IP"])
    members = database_members(addresses)
    return jsonify(pools=pools, cluster_apps=cluster_apps, reconcilers=reconcilers, services=services,
                   database=members, vips=vip_holders(serving_node(), members))
