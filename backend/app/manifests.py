"""Manifests per node pool (feature roadmap 4, specs/manifests-plan.md). An operator stores Kubernetes YAML.
The appliance refuses unsafe pods, adds the pool nodeSelector to every pod template of a pool manifest, and
queues a server side dry run. The admin nodes write only text that passed the dry run to the k3s manifest
directory. Every route needs a session.

The functions above the routes hold the rules and touch no database."""
import copy
import re

import psycopg2.errors
import yaml
from flask import Blueprint, jsonify, request, session

from . import queue
from .db import get_db
from .validate import Invalid

bp = Blueprint("manifests", __name__, url_prefix="/api/manifests")

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$")
MAX_BYTES = 256 * 1024
MAX_DOCS = 50
POOL_KEY = "appliance/pool"
# Capabilities a container may add. Anything else gives it power over the node.
ALLOWED_CAPS = {"NET_BIND_SERVICE"}
# Pod spec of each workload kind, as a path from the object.
POD_PATHS = {
    "Pod": ("spec",),
    "ReplicationController": ("spec", "template", "spec"),
    "Deployment": ("spec", "template", "spec"),
    "ReplicaSet": ("spec", "template", "spec"),
    "StatefulSet": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"),
    "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}


def parse_documents(text):
    """The YAML documents of text as a list of objects, or raise Invalid. Anchors and aliases are refused,
    because a small file of nested aliases expands to gigabytes."""
    if not isinstance(text, str) or not text.strip():
        raise Invalid("the manifest is empty")
    if len(text.encode()) > MAX_BYTES:
        raise Invalid("the manifest is larger than %d KiB" % (MAX_BYTES // 1024))
    try:
        if any(isinstance(e, yaml.AliasEvent) for e in yaml.parse(text)):
            raise Invalid("anchors and aliases are not accepted")
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or "invalid YAML"
        mark = getattr(exc, "problem_mark", None)
        raise Invalid("YAML error: %s%s" % (problem, " (line %d)" % (mark.line + 1) if mark else "")) from None
    if not docs:
        raise Invalid("the manifest is empty")
    if len(docs) > MAX_DOCS:
        raise Invalid("a manifest holds at most %d objects" % MAX_DOCS)
    for i, doc in enumerate(docs, 1):
        meta = doc.get("metadata") if isinstance(doc, dict) else None
        if (not isinstance(meta, dict) or not isinstance(doc.get("apiVersion"), str)
                or not isinstance(doc.get("kind"), str) or not isinstance(meta.get("name"), str)):
            raise Invalid("object %d needs apiVersion, kind and metadata.name" % i)
        if doc["kind"] == "List":
            raise Invalid("object %d is a List. Write its items as separate objects." % i)
    return docs


def pod_specs(doc):
    """The pod specs inside one object. They are the live dicts, so a change shows in doc."""
    node = doc
    for key in POD_PATHS.get(doc["kind"], ()):
        node = node.get(key) if isinstance(node, dict) else None
    return [node] if isinstance(node, dict) and doc["kind"] in POD_PATHS else []


def check_pod_spec(spec, where):
    """Refuse the settings that give a pod power over its node."""
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(key):
            raise Invalid("%s sets %s" % (where, key))
    for volume in spec.get("volumes") or []:
        if isinstance(volume, dict) and "hostPath" in volume:
            raise Invalid("%s uses a hostPath volume" % where)
    for group in ("containers", "initContainers", "ephemeralContainers"):
        for c in spec.get(group) or []:
            if not isinstance(c, dict):
                continue
            ctx = c.get("securityContext") or {}
            if ctx.get("privileged") or ctx.get("allowPrivilegeEscalation"):
                raise Invalid("%s runs container %s with privileges" % (where, c.get("name", "?")))
            extra = set((ctx.get("capabilities") or {}).get("add") or []) - ALLOWED_CAPS
            if extra:
                raise Invalid("%s adds the capabilities %s" % (where, ", ".join(sorted(extra))))
            for port in c.get("ports") or []:
                if isinstance(port, dict) and port.get("hostPort"):
                    raise Invalid("%s uses hostPort %s" % (where, port["hostPort"]))


def render(text, pool):
    """Check text and return the YAML the cluster receives. A pool manifest gets the nodeSelector
    appliance/pool=<pool> in each pod template. Raises Invalid."""
    docs = copy.deepcopy(parse_documents(text))
    for doc in docs:
        where = "%s %s" % (doc["kind"], doc["metadata"]["name"])
        for spec in pod_specs(doc):
            check_pod_spec(spec, where)
            if pool is None:
                continue
            if spec.get("nodeName"):
                raise Invalid("%s sets nodeName, which skips the scheduler and the pool" % where)
            selector = spec.setdefault("nodeSelector", {})
            if not isinstance(selector, dict) or selector.get(POOL_KEY, pool) != pool:
                raise Invalid("%s selects another pool with %s. The appliance sets that key." % (where, POOL_KEY))
            selector[POOL_KEY] = pool
    return yaml.safe_dump_all(docs, sort_keys=False, default_flow_style=False)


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
