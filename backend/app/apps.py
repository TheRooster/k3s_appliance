"""Apps of node pools (feature roadmap 4, specs/manifests-plan.md). An app holds the manifests of one deployment
(namespace, volume, claim, deployment, service) in a set order. The pool belongs to the app. Saving a manifest
queues an operation of the join service that applies that manifest. Deploy queues one that applies every manifest
in order, and so does the creation of an app with manifests. Every route needs a session.

An operation reads the rows when it runs, so a route refuses a change while an operation of the app is open."""
import psycopg2.errors
from flask import Blueprint, jsonify, request, session

from . import manifests, queue
from .db import get_db
from .validate import Invalid

bp = Blueprint("apps", __name__, url_prefix="/api/apps")

APP_COLUMNS = "name, pool, state, message, created_by, updated_at"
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
            "updated_at": r[5].isoformat()}


def _manifest(r, content=None):
    out = {"name": r[0], "state": r[1], "message": r[2], "position": r[3], "updated_at": r[4].isoformat(),
           "type": r[5]}
    if content is not None:
        out["content"] = content
    return out


def _lock_app(cur, name):
    cur.execute("SELECT %s FROM apps WHERE name = %%s FOR UPDATE" % APP_COLUMNS, (name,))
    return cur.fetchone()


@bp.get("")
def list_apps():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s FROM apps ORDER BY name" % APP_COLUMNS)
        apps = [dict(_app(r), manifests=[]) for r in cur.fetchall()]
        by_name = {a["name"]: a for a in apps}
        cur.execute("SELECT app, %s FROM manifests ORDER BY app, position, name" % MANIFEST_COLUMNS)
        for r in cur.fetchall():
            by_name[r[0]]["manifests"].append(_manifest(r[1:]))
    return jsonify(apps=apps)


@bp.post("")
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
        items = manifests.parse_new(body.get("manifests", []), pool, body["name"])
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    try:
        with db, db.cursor() as cur:
            name, user = body["name"], session["user"]
            cur.execute("INSERT INTO apps (name, pool, state, created_by) VALUES (%s, %s, %s, %s) RETURNING "
                        + APP_COLUMNS, (name, pool, "deploying" if items else "idle", user))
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
    except psycopg2.errors.ForeignKeyViolation:
        return jsonify(error="unknown pool"), 400


@bp.delete("/<app>")
def delete_app(app):
    """Without objects the rows go now and the objects stay in the cluster. With ?objects=true the join service
    deletes the objects of the manifests in reverse order first."""
    objects = request.args.get("objects") == "true"
    db = get_db()
    with db, db.cursor() as cur:
        if _lock_app(cur, app) is None:
            return jsonify(error="unknown app"), 404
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
def deploy_app(app):
    db = get_db()
    with db, db.cursor() as cur:
        row = _lock_app(cur, app)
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
def set_order(app):
    body = request.get_json(silent=True)
    names = body.get("names") if isinstance(body, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return jsonify(error="names is the list of the manifest names in the new order"), 400
    db = get_db()
    with db, db.cursor() as cur:
        if _lock_app(cur, app) is None:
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
def get_manifest(app, name):
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s, content FROM manifests WHERE app = %%s AND name = %%s" % MANIFEST_COLUMNS, (app, name))
        row = cur.fetchone()
    if row is None:
        return jsonify(error="unknown manifest"), 404
    return jsonify(manifest=_manifest(row[:6], row[6]))


@bp.put("/<app>/manifests/<name>")
def put_manifest(app, name):
    body = request.get_json(silent=True)
    db = get_db()
    with db, db.cursor() as cur:
        row = _lock_app(cur, app)
        if row is None:
            return jsonify(error="unknown app"), 404
        if row[2] == "deleting":
            return jsonify(error="the app is being deleted"), 409
        try:
            content = manifests.parse_content(name, body, row[1], app)
            kind = manifests.parse_type(body)
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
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
def delete_manifest(app, name):
    """Without objects the row goes now and the objects stay in the cluster. With ?objects=true the join service
    deletes the objects first."""
    objects = request.args.get("objects") == "true"
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT applied IS NOT NULL FROM manifests WHERE app = %s AND name = %s FOR UPDATE", (app, name))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown manifest"), 404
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
