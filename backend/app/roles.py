"""Roles and their grants (permissions.py). A user with Role read lists them, one with Role write creates and edits a
role, one with Role delete deletes it. A role edit needs every grant it adds or removes, and a delete every grant of
the role, so nobody hands out or takes away more than they hold. The built-in role admin holds (*, *, *) and cannot
be changed or deleted. Every user reads the catalogue of objects and actions, which the Roles panel draws."""
import re

import psycopg2.errors
from flask import Blueprint, g, jsonify, request

from . import permissions
from .db import get_db
from .permissions import requires
from .validate import Invalid

bp = Blueprint("roles", __name__, url_prefix="/api")

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
MAX_GRANTS = 500


def parse_role(body, new):
    """(name or None, description, grants) of a role body, or Invalid."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    name = body.get("name") if new else None
    if new and (not isinstance(name, str) or not NAME.fullmatch(name)):
        raise Invalid("name must be 1 to 32 lowercase letters, digits and -, starting and ending with a letter or "
                      "digit")
    description = body.get("description", "")
    if not isinstance(description, str) or len(description) > 200:
        raise Invalid("description is text of up to 200 characters")
    items = body.get("grants")
    if not isinstance(items, list) or len(items) > MAX_GRANTS:
        raise Invalid("grants is a list of up to %d permissions" % MAX_GRANTS)
    try:
        grants = frozenset(permissions.check_grant(i) for i in items)
    except ValueError as exc:
        raise Invalid(str(exc)) from None
    return name, description, grants


def _save_grants(cur, name, grants):
    cur.execute("DELETE FROM role_permissions WHERE role = %s", (name,))
    cur.executemany("INSERT INTO role_permissions (role, object, action, scope) VALUES (%s, %s, %s, %s)",
                    [(name, o, a, s) for o, a, s in sorted(grants)])


def _check_held(changed):
    if not permissions.holds_all(g.grants, changed):
        missing = [x for x in changed if not permissions.covers(g.grants, *x)]
        raise permissions.Denied("you can only grant or take away what you hold. Missing: %s"
                                 % ", ".join("%s %s %s" % (a, o, s) for o, a, s in sorted(missing)))


@bp.get("/permissions")
@requires(None, None)
def catalogue():
    return jsonify(objects=permissions.catalogue())


@bp.get("/roles")
@requires("Role", "read")
def list_roles():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT r.name, r.description, r.builtin, "
                    "(SELECT count(*) FROM user_roles u WHERE u.role = r.name) "
                    "FROM roles r ORDER BY r.builtin DESC, r.name")
        roles = cur.fetchall()
        cur.execute("SELECT role, object, action, scope FROM role_permissions")
        grants = {}
        for role, o, a, s in cur.fetchall():
            grants.setdefault(role, set()).add((o, a, s))
    return jsonify(roles=[{"name": n, "description": d, "builtin": b, "users": u,
                           "grants": permissions.as_list(grants.get(n, ()))} for n, d, b, u in roles])


@bp.post("/roles")
@requires("Role", "write")
def create_role():
    try:
        name, description, grants = parse_role(request.get_json(silent=True), True)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    _check_held(grants)
    db = get_db()
    try:
        with db, db.cursor() as cur:
            cur.execute("INSERT INTO roles (name, description) VALUES (%s, %s)", (name, description))
            _save_grants(cur, name, grants)
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="role %s exists already" % name), 409
    return jsonify(role=name), 201


@bp.put("/roles/<name>")
@requires("Role", "write")
def edit_role(name):
    try:
        _, description, grants = parse_role(request.get_json(silent=True), False)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT builtin FROM roles WHERE name = %s FOR UPDATE", (name,))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown role"), 404
        if row[0]:
            return jsonify(error="role %s is built in and cannot change" % name), 400
        cur.execute("SELECT object, action, scope FROM role_permissions WHERE role = %s", (name,))
        _check_held(grants ^ {tuple(r) for r in cur.fetchall()})
        cur.execute("UPDATE roles SET description = %s WHERE name = %s", (description, name))
        _save_grants(cur, name, grants)
    return jsonify(role=name)


@bp.delete("/roles/<name>")
@requires("Role", "delete")
def delete_role(name):
    """The users of the role lose its grants at their next request."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT builtin FROM roles WHERE name = %s FOR UPDATE", (name,))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown role"), 404
        if row[0]:
            return jsonify(error="role %s is built in and cannot be deleted" % name), 400
        cur.execute("SELECT object, action, scope FROM role_permissions WHERE role = %s", (name,))
        _check_held({tuple(r) for r in cur.fetchall()})
        cur.execute("DELETE FROM roles WHERE name = %s", (name,))
    return "", 204
