"""Namespaces of apps (specs/permissions-plan.md). Each app runs in one namespace, and several apps can share one. A
namespace is a row here first. The join service creates it in the cluster before the first manifest of an app in it
is applied. Deleting an app leaves the namespace. Deleting a namespace needs no app in it, and queues
delete_namespace, which deletes the cluster namespace with what is left in it, then the row. The built-in namespace
default cannot be deleted. Permissions have the namespace name as scope."""
import re

import psycopg2.errors
from flask import Blueprint, jsonify, request, session

from . import permissions, queue
from .db import get_db
from .permissions import require, requires

bp = Blueprint("namespaces", __name__, url_prefix="/api/namespaces")

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# k3s and Kubernetes own these. kube-system holds the controllers whose accounts can do anything.
RESERVED = ("kube-",)


def check_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return "a namespace name is 1 to 63 lowercase letters, digits and dashes, starting and ending with a letter " \
               "or digit"
    if name.startswith(RESERVED):
        return "namespaces that start with kube- belong to Kubernetes"
    return None


@bp.get("")
@requires("Namespace", "read")
def list_namespaces():
    """The namespaces the user may read, with the apps in each and whether a delete is open."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT n.name, n.builtin, n.created_by, n.created_at, "
                    "COALESCE((SELECT array_agg(a.name ORDER BY a.name) FROM apps a WHERE a.namespace = n.name), "
                    "'{}'), "
                    "EXISTS (SELECT 1 FROM node_ops o WHERE o.target = 'namespace:' || n.name "
                    "AND o.state IN ('requested', 'running')) FROM namespaces n ORDER BY n.name")
        rows = cur.fetchall()
    return jsonify(namespaces=[{"name": n, "builtin": b, "created_by": by, "created_at": at.isoformat(),
                                "apps": list(apps), "deleting": deleting}
                               for n, b, by, at, apps, deleting in rows if permissions.can("Namespace", "read", n)])


@bp.post("")
@requires("Namespace", "write")
def create_namespace():
    body = request.get_json(silent=True)
    name = body.get("name") if isinstance(body, dict) else None
    error = check_name(name)
    if error:
        return jsonify(error=error), 400
    require("Namespace", "write", name)
    db = get_db()
    try:
        with db, db.cursor() as cur:
            cur.execute("INSERT INTO namespaces (name, created_by) VALUES (%s, %s)", (name, session["user"]))
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="namespace %s exists already" % name), 409
    return jsonify(namespace=name), 201


@bp.delete("/<name>")
@requires("Namespace", "delete")
def delete_namespace(name):
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT builtin FROM namespaces WHERE name = %s FOR UPDATE", (name,))
        row = cur.fetchone()
        if row is None or not permissions.can("Namespace", "read", name):
            return jsonify(error="unknown namespace"), 404
        require("Namespace", "delete", name)
        if row[0]:
            return jsonify(error="namespace %s is built in" % name), 400
        cur.execute("SELECT string_agg(name, ', ' ORDER BY name) FROM apps WHERE namespace = %s", (name,))
        apps = cur.fetchone()[0]
        if apps:
            return jsonify(error="delete the apps in namespace %s first: %s" % (name, apps)), 409
        op_id = queue.insert_op_once(cur, "delete_namespace", "namespace:" + name, session["user"], target_name=name)
        if op_id is None:
            return jsonify(error="namespace %s is being deleted" % name), 409
    return jsonify(op_id=op_id), 202
