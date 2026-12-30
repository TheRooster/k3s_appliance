"""Apps of node pools (feature roadmap 4, specs/manifests-plan.md). An app holds the manifests of one deployment
(namespace, volume, claim, deployment, service) in a set order. The pool belongs to the app. Saving a manifest
queues an operation of the join service that applies that manifest. Deploy queues one that applies every manifest
in order, and so does the creation of an app with manifests. Each app runs in one namespace (namespaces.py).
Permissions (permissions.py) have the app's namespace as scope: App for the app itself, App.<Kind> for the manifests
that hold objects of that kind.

An operation reads the rows when it runs, so a route refuses a change while an operation of the app is open."""
import psycopg2.errors
from flask import Blueprint, jsonify, request, session

from appliance_common import manifest_rules

from . import manifests, permissions, queue
from .db import get_db
from .permissions import require, requires
from .validate import Invalid

bp = Blueprint("apps", __name__, url_prefix="/api/apps")

APP_COLUMNS = "name, pool, state, message, created_by, updated_at, namespace"
MANIFEST_COLUMNS = "name, state, message, position, updated_at, type"
BUSY = "an operation on this app is still running. Try again in a moment."


def manifest_target(app, name):
    return "manifest:%s/%s" % (app, name)


def busy(cur, app):
    """True when an operation of the app or of one of its manifests is open."""
    cur.execute("SELECT count(*) FROM node_ops WHERE state IN ('requested', 'running') "
                "AND (target = %s OR target LIKE %s)", ("app:" + app, "manifest:%s/%%" % app))
    return cur.fetchone()[0] > 0


def _app(r):
    return {"name": r[0], "pool": r[1], "state": r[2], "message": r[3], "created_by": r[4],
            "updated_at": r[5].isoformat(), "namespace": r[6]}


def _manifest(r, content=None):
    out = {"name": r[0], "state": r[1], "message": r[2], "position": r[3], "updated_at": r[4].isoformat(),
           "type": r[5]}
    if content is not None:
        out["content"] = content
    return out


def _lock_app(cur, name):
    cur.execute("SELECT %s FROM apps WHERE name = %%s FOR UPDATE" % APP_COLUMNS, (name,))
    return cur.fetchone()


def _app_or_none(cur, name, action):
    """The locked row of the app, after the check of App action in its namespace, or None for an unknown app. An
    app in a namespace the user may not read counts as unknown."""
    row = _lock_app(cur, name)
    if row is None or not permissions.can("App", "read", row[6]):
        return None
    require("App", action, row[6])
    return row


def check_kinds(namespace, action, *texts):
    """Raise Denied unless the user may act on every kind of object in the texts, in namespace."""
    for kind in sorted(set().union(*(manifest_rules.kinds(t) for t in texts if t))):
        require(permissions.kind_object(kind), action, namespace)


def _contents(cur, app):
    cur.execute("SELECT content FROM manifests WHERE app = %s", (app,))
    return [r[0] for r in cur.fetchall()]


@bp.get("")
@requires("App", "read")
def list_apps():
    """The apps of the namespaces the user may read."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s FROM apps ORDER BY name" % APP_COLUMNS)
        apps = [dict(_app(r), manifests=[]) for r in cur.fetchall() if permissions.can("App", "read", r[6])]
        by_name = {a["name"]: a for a in apps}
        cur.execute("SELECT app, %s FROM manifests ORDER BY app, position, name" % MANIFEST_COLUMNS)
        for r in cur.fetchall():
            if r[0] in by_name:
                by_name[r[0]]["manifests"].append(_manifest(r[1:]))
    return jsonify(apps=apps)


@bp.post("")
@requires("App", "write")
def create_app():
    """With manifests, the app, its manifests and the deploy are one transaction. A PUT for each would not do: the
    first one starts an apply, and the app takes no change while that runs."""
    body = request.get_json(silent=True)
    try:
        if not isinstance(body, dict) or not isinstance(body.get("name"), str):
            raise Invalid("name is required")
        manifests.check_name(body["name"], "app")
        pool = body.get("pool")
        if pool is not None and (not isinstance(pool, str) or not pool):
            raise Invalid("pool is a pool name, or null for the whole cluster")
        namespace = body.get("namespace")
        if not isinstance(namespace, str) or not namespace:
            raise Invalid("namespace is the name of a namespace")
        items = manifests.parse_new(body.get("manifests", []), pool, body["name"], namespace)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    require("App", "write", namespace)
    check_kinds(namespace, "write", *(content for _, _, content in items))
    db = get_db()
    try:
        with db, db.cursor() as cur:
            name, user = body["name"], session["user"]
            cur.execute("SELECT 1 FROM node_ops WHERE target = %s AND state IN ('requested', 'running')",
                        ("namespace:" + namespace,))
            if cur.fetchone():
                return jsonify(error="namespace %s is being deleted" % namespace), 409
            cur.execute("INSERT INTO apps (name, pool, state, created_by, namespace) VALUES (%s, %s, %s, %s, %s) "
                        "RETURNING " + APP_COLUMNS, (name, pool, "deploying" if items else "idle", user, namespace))
            app, saved = _app(cur.fetchone()), []
            for position, (item, kind, content) in enumerate(items):
                cur.execute("INSERT INTO manifests (app, name, type, content, state, position, created_by) "
                            "VALUES (%s, %s, %s, %s, 'saved', %s, %s) RETURNING " + MANIFEST_COLUMNS,
                            (name, item, kind, content, position, user))
                saved.append(_manifest(cur.fetchone()))
            # A deleted app of this name can leave an open operation behind.
            if items and queue.insert_op_once(cur, "deploy_app", "app:" + name, user, target_name=name) is None:
                db.rollback()
                return jsonify(error=BUSY), 409
            return jsonify(app=dict(app, manifests=saved)), 201
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="app %s exists already" % body["name"]), 409
    except psycopg2.errors.ForeignKeyViolation as exc:
        return jsonify(error="unknown namespace" if "apps_namespace" in str(exc) else "unknown pool"), 400


@bp.delete("/<app>")
@requires("App", "delete")
def delete_app(app):
    """Without objects the rows go now and the objects stay in the cluster. With ?objects=true the join service
    deletes the objects of the manifests in reverse order first. Either way the user needs delete on every kind in
    the manifests."""
    objects = request.args.get("objects") == "true"
    db = get_db()
    with db, db.cursor() as cur:
        row = _app_or_none(cur, app, "delete")
        if row is None:
            return jsonify(error="unknown app"), 404
        check_kinds(row[6], "delete", *_contents(cur, app))
        if busy(cur, app):
            return jsonify(error=BUSY), 409
        cur.execute("SELECT count(*) FROM manifests WHERE app = %s AND applied IS NOT NULL", (app,))
        if not objects or not cur.fetchone()[0]:
            cur.execute("DELETE FROM manifests WHERE app = %s", (app,))
            cur.execute("DELETE FROM apps WHERE name = %s", (app,))
            return "", 204
        op_id = queue.insert_op_once(cur, "delete_app", "app:" + app, session["user"], target_name=app)
        if op_id is None:
            return jsonify(error=BUSY), 409
        cur.execute("UPDATE apps SET state = 'deleting', message = NULL, updated_at = now() WHERE name = %s", (app,))
        return jsonify(op_id=op_id), 202


@bp.post("/<app>/deploy")
@requires("App", "write")
def deploy_app(app):
    db = get_db()
    with db, db.cursor() as cur:
        row = _app_or_none(cur, app, "write")
        if row is None:
            return jsonify(error="unknown app"), 404
        if row[2] == "deleting":
            return jsonify(error="the app is being deleted"), 409
        if busy(cur, app):
            return jsonify(error=BUSY), 409
        cur.execute("SELECT count(*) FROM manifests WHERE app = %s", (app,))
        if not cur.fetchone()[0]:
            return jsonify(error="the app has no manifest"), 409
        op_id = queue.insert_op_once(cur, "deploy_app", "app:" + app, session["user"], target_name=app)
        if op_id is None:
            return jsonify(error=BUSY), 409
        cur.execute("UPDATE apps SET state = 'deploying', message = NULL, updated_at = now() WHERE name = %s", (app,))
        return jsonify(op_id=op_id), 202


@bp.post("/<app>/order")
@requires("App", "write")
def set_order(app):
    body = request.get_json(silent=True)
    names = body.get("names") if isinstance(body, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return jsonify(error="names is the list of the manifest names in the new order"), 400
    db = get_db()
    with db, db.cursor() as cur:
        if _app_or_none(cur, app, "write") is None:
            return jsonify(error="unknown app"), 404
        if busy(cur, app):
            return jsonify(error=BUSY), 409
        cur.execute("SELECT name FROM manifests WHERE app = %s", (app,))
        if sorted(names) != sorted(r[0] for r in cur.fetchall()):
            return jsonify(error="names must list every manifest of the app once"), 400
        for position, name in enumerate(names):
            cur.execute("UPDATE manifests SET position = %s WHERE app = %s AND name = %s", (position, app, name))
    return jsonify(names=names)


@bp.get("/<app>/manifests/<name>")
@requires("App", "read")
def get_manifest(app, name):
    """The text needs read on every kind it holds, so a role can see an app without its Secrets."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s, m.content, a.namespace FROM manifests m JOIN apps a ON a.name = m.app "
                    "WHERE m.app = %%s AND m.name = %%s" % ", ".join("m." + c for c in MANIFEST_COLUMNS.split(", ")),
                    (app, name))
        row = cur.fetchone()
    if row is None or not permissions.can("App", "read", row[7]):
        return jsonify(error="unknown manifest"), 404
    check_kinds(row[7], "read", row[6])
    return jsonify(manifest=_manifest(row[:6], row[6]))


@bp.put("/<app>/manifests/<name>")
@requires("App", "write")
def put_manifest(app, name):
    """Needs write on every kind of the new text and of the text it replaces."""
    body = request.get_json(silent=True)
    db = get_db()
    with db, db.cursor() as cur:
        row = _app_or_none(cur, app, "write")
        if row is None:
            return jsonify(error="unknown app"), 404
        if row[2] == "deleting":
            return jsonify(error="the app is being deleted"), 409
        try:
            content = manifests.parse_content(name, body, row[1], app, row[6])
            kind = manifests.parse_type(body)
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
        cur.execute("SELECT content FROM manifests WHERE app = %s AND name = %s", (app, name))
        old = cur.fetchone()
        check_kinds(row[6], "write", content, old[0] if old else None)
        if busy(cur, app):
            return jsonify(error=BUSY), 409
        if queue.insert_op_once(cur, "apply_manifest", manifest_target(app, name), session["user"],
                                target_name=name) is None:
            return jsonify(error=BUSY), 409
        cur.execute("INSERT INTO manifests (app, name, type, content, position, created_by) "
                    "VALUES (%s, %s, %s, %s, "
                    "(SELECT COALESCE(max(position) + 1, 0) FROM manifests WHERE app = %s), %s) "
                    "ON CONFLICT (app, name) DO UPDATE SET type = EXCLUDED.type, content = EXCLUDED.content, "
                    "state = 'checking', message = NULL, updated_at = now() RETURNING " + MANIFEST_COLUMNS,
                    (app, name, kind, content, app, session["user"]))
        return jsonify(manifest=_manifest(cur.fetchone())), 200


@bp.delete("/<app>/manifests/<name>")
@requires("App", "write")
def delete_manifest(app, name):
    """Without objects the row goes now and the objects stay in the cluster. With ?objects=true the join service
    deletes the objects first. Needs App write and delete on every kind of the manifest."""
    objects = request.args.get("objects") == "true"
    db = get_db()
    with db, db.cursor() as cur:
        app_row = _app_or_none(cur, app, "write")
        cur.execute("SELECT applied IS NOT NULL, content FROM manifests WHERE app = %s AND name = %s FOR UPDATE",
                    (app, name))
        row = cur.fetchone()
        if app_row is None or row is None:
            return jsonify(error="unknown manifest"), 404
        check_kinds(app_row[6], "delete", row[1])
        if busy(cur, app):
            return jsonify(error=BUSY), 409
        if not objects or not row[0]:
            cur.execute("DELETE FROM manifests WHERE app = %s AND name = %s", (app, name))
            return "", 204
        op_id = queue.insert_op_once(cur, "delete_manifest", manifest_target(app, name), session["user"],
                                     target_name=name)
        if op_id is None:
            return jsonify(error=BUSY), 409
        cur.execute("UPDATE manifests SET state = 'deleting', message = NULL, updated_at = now() "
                    "WHERE app = %s AND name = %s", (app, name))
        return jsonify(op_id=op_id), 202
