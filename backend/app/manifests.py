"""Manifests per node pool (feature roadmap 4, specs/manifests-plan.md). An operator stores Kubernetes YAML.
The appliance refuses unsafe pods, adds the pool nodeSelector to every pod template of a pool manifest, and
queues a server side dry run. The admin nodes write only text that passed the dry run to the k3s manifest
directory. Every route needs a session.

The functions above the routes hold the rules and touch no database."""
import re

import psycopg2.errors
from flask import Blueprint, jsonify, request, session

from appliance_common import manifest_rules as rules

from . import queue
from .db import get_db
from .validate import Invalid

bp = Blueprint("manifests", __name__, url_prefix="/api/manifests")

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$")
MAX_BYTES = rules.MAX_BYTES


def parse_documents(text):
    try:
        return rules.parse_documents(text)
    except rules.ManifestError as exc:
        raise Invalid(str(exc)) from None


def render(text, pool):
    """Check text and return the YAML the cluster receives. Raises Invalid."""
    try:
        return rules.render(text, pool)
    except rules.ManifestError as exc:
        raise Invalid(str(exc)) from None


def parse_request(name, body):
    """(pool or None, content) of a PUT body, or raise Invalid."""
    if not NAME.match(name):
        raise Invalid("a manifest name is 1 to 50 characters: lowercase letters, digits and dashes")
    if not isinstance(body, dict) or not isinstance(body.get("content"), str):
        raise Invalid("content is required")
    pool = body.get("pool")
    if pool is not None and (not isinstance(pool, str) or not pool):
        raise Invalid("pool is a pool name, or null for the whole cluster")
    render(body["content"], pool)
    return pool, body["content"]


COLUMNS = "name, pool, state, message, updated_at, created_by"


def _row(r, content=None):
    out = {"name": r[0], "pool": r[1], "state": r[2], "message": r[3], "updated_at": r[4].isoformat(),
           "created_by": r[5]}
    if content is not None:
        out["content"] = content
    return out


@bp.get("")
def list_manifests():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s FROM manifests ORDER BY name" % COLUMNS)
        return jsonify(manifests=[_row(r) for r in cur.fetchall()])


@bp.get("/<name>")
def get_manifest(name):
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s, content FROM manifests WHERE name = %%s" % COLUMNS, (name,))
        row = cur.fetchone()
    if row is None:
        return jsonify(error="unknown manifest"), 404
    return jsonify(manifest=_row(row[:6], row[6]))


@bp.put("/<name>")
def put_manifest(name):
    try:
        pool, content = parse_request(name, request.get_json(silent=True))
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    try:
        with db, db.cursor() as cur:
            # The check reads the row when it runs, so only one may be open per manifest.
            if queue.insert_op_once(cur, "check_manifest", "manifest:" + name, session["user"],
                                    target_name=name) is None:
                return jsonify(error="an operation on this manifest is still running. Save again in a moment."), 409
            cur.execute(
                "INSERT INTO manifests (name, pool, content, created_by) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (name) DO UPDATE SET pool = EXCLUDED.pool, content = EXCLUDED.content, "
                "state = 'checking', message = NULL, updated_at = now() WHERE manifests.state <> 'deleting' "
                "RETURNING " + COLUMNS, (name, pool, content, session["user"]))
            row = cur.fetchone()
            if row is None:
                db.rollback()
                return jsonify(error="the manifest is being deleted"), 409
            return jsonify(manifest=_row(row)), 200
    except psycopg2.errors.ForeignKeyViolation:
        return jsonify(error="unknown pool"), 400


@bp.delete("/<name>")
def delete_manifest(name):
    """Without objects the row goes now and the admin nodes remove the file. With ?objects=true the cluster
    objects go first, through an operation of the join service, which holds the kubectl rights."""
    objects = request.args.get("objects") == "true"
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT applied IS NOT NULL FROM manifests WHERE name = %s FOR UPDATE", (name,))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown manifest"), 404
        if not objects or not row[0]:
            cur.execute("DELETE FROM manifests WHERE name = %s", (name,))
            return "", 204
        op_id = queue.insert_op_once(cur, "delete_manifest", "manifest:" + name, session["user"], target_name=name)
        if op_id is None:
            return jsonify(error="an operation on this manifest is still running. Try again in a moment."), 409
        cur.execute("UPDATE manifests SET state = 'deleting', message = NULL, updated_at = now() WHERE name = %s",
                    (name,))
        return jsonify(op_id=op_id), 202
