"""Rows of the audit_log table: who changed what.

record() writes a row through the cursor of the change, so a change that rolls back leaves no row. The image routes
and the image assignment use it, with detail that only the route knows.

after_request() writes a row for every other change made through the API: a POST, PUT, PATCH or DELETE under /api/
that ended with a status below 400. The row holds the route, the path, the status and a short list of body fields
that hold no secret. It goes in after the change committed, in a transaction of its own, so an error there
leaves the change in place and logs a warning.

GET /api/audit lists the rows, newest first."""
import json
import logging

from flask import Blueprint, g, jsonify, request, session
from psycopg2.extras import Json

from .db import get_db
from .permissions import requires

bp = Blueprint("audit", __name__, url_prefix="/api")
log = logging.getLogger(__name__)

# Routes that write a fuller row of their own, and the chunk upload, which is one request per 8 MiB.
OWN_ROWS = {"images.create_image", "images.finish_image", "images.delete_image", "pools.assign_image",
            "images.upload_chunk", "api.not_found"}
# Body fields that name what changed. Passwords, tokens and key text stay out.
BODY_FIELDS = ("name", "username", "label", "hostname", "pool", "pools", "nodes", "node_ids", "force", "image_id",
               "order", "boot_mode", "labels", "taints", "roles", "namespace", "grants", "domains", "provider",
               "server")
# A label for each route, so the list reads as actions. A new route gets its method and rule.
ACTIONS = {
    "api.login": "sign in", "api.logout": "sign out",
    "admin_nodes.remove_admin_node": "remove admin node", "admin_nodes.issue_join": "issue admin join command",
    "admin_nodes.confirm_join": "confirm admin join", "admin_nodes.cleanup_join": "clean up failed admin join",
    "apps.create_app": "create app", "apps.delete_app": "delete app", "apps.deploy_app": "deploy app",
    "apps.put_manifest": "save manifest", "apps.delete_manifest": "delete manifest",
    "apps.set_order": "order manifests",
    "nodes.deprovision": "deprovision worker", "nodes.set_pre_config": "save worker pre-config",
    "nodes.reboot": "reboot worker", "nodes.assign_pool": "assign workers to a pool",
    "pools.create_pool": "create pool", "pools.edit_pool": "edit pool", "pools.delete_pool": "delete pool",
    "sshkeys.add_key": "add SSH key", "sshkeys.delete_key": "delete SSH key",
    "users.add_user": "add user", "users.delete_user": "delete user", "users.set_roles": "change user roles",
    "users.change_password": "change password",
    "roles.create_role": "create role", "roles.edit_role": "edit role", "roles.delete_role": "delete role",
    "namespaces.create_namespace": "create namespace", "namespaces.delete_namespace": "delete namespace",
    "tls.upload_certificate": "upload admin UI certificate", "tls.set_acme": "set up ACME certificate",
    "tls.renew": "renew ACME certificate", "tls.use_self_signed": "use self-signed certificate",
}
CHANGES = ("POST", "PUT", "PATCH", "DELETE")


def record(cur, action, obj, detail=None):
    cur.execute("INSERT INTO audit_log (username, action, object, detail) VALUES (%s, %s, %s, %s)",
                (session["user"], action, obj, Json(detail or {})))


def remember_user():
    """before_request: sign-out clears the session before after_request runs, so the name is kept here."""
    g.audit_user = session.get("user")


def _short(value):
    text = json.dumps(value)
    return value if len(text) <= 200 else text[:197] + "..."


def after_request(resp):
    endpoint = request.endpoint or ""
    user = session.get("user") or g.get("audit_user")
    if (request.method not in CHANGES or not request.path.startswith("/api/") or resp.status_code >= 400
            or endpoint in OWN_ROWS or not user):
        return resp
    body = request.get_json(silent=True)
    detail = {"status": resp.status_code}
    detail.update({k: str(v) for k, v in (request.view_args or {}).items()})
    if isinstance(body, dict):
        detail.update({k: _short(body[k]) for k in BODY_FIELDS if k in body})
    action = ACTIONS.get(endpoint, "%s %s" % (request.method, request.url_rule.rule if request.url_rule else ""))
    try:
        db = get_db()
        with db, db.cursor() as cur:
            cur.execute("INSERT INTO audit_log (username, action, object, detail) VALUES (%s, %s, %s, %s)",
                        (user, action, request.path[len("/api/"):], Json(detail)))
    except Exception as exc:  # noqa: BLE001  the change committed already, so a failed row must not turn it into a 500
        log.warning("no audit row for %s %s by %s: %s", request.method, request.path, user, exc)
    return resp


@bp.get("/audit")
@requires("Audit", "read")
def list_audit():
    """?limit=N (1 to 500, default 100), ?before=ID for the page after, ?q=TEXT to match user, action or object."""
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
        before = int(request.args["before"]) if request.args.get("before") else None
    except ValueError:
        return jsonify(error="limit and before must be whole numbers"), 400
    q = (request.args.get("q") or "").strip()[:100]
    where, args = [], []
    if before is not None:
        where.append("audit_id < %s")
        args.append(before)
    if q:
        where.append("(username ILIKE %s OR action ILIKE %s OR object ILIKE %s)")
        args += ["%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"] * 3
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT audit_id, at, username, action, object, detail FROM audit_log"
                    + (" WHERE " + " AND ".join(where) if where else "")
                    + " ORDER BY audit_id DESC LIMIT %s", args + [limit + 1])
        rows = cur.fetchall()
    entries = [{"id": r[0], "at": r[1].isoformat(), "user": r[2], "action": r[3], "object": r[4], "detail": r[5]}
               for r in rows[:limit]]
    return jsonify(entries=entries, more=len(rows) > limit)
