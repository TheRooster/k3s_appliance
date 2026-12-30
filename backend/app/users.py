"""Admin UI users and the roles of each user (permissions.py). A user with User read lists the users. One with User
write adds a user and sets the roles of a user, and one with User delete deletes another. Each of those needs every
grant of every role it gives, takes or deletes with the user, so nobody hands out or takes away more than they hold.
An admin cannot delete themselves or take admin from themselves, so one admin stays. Every user changes their own
password with the current one. A deleted user's sessions end at their next request, because auth._session_now
finds no row for them. python3 -m app.create_user gives role admin, for the install and for a lost password."""
import re

from flask import Blueprint, g, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from . import auth, permissions
from .db import get_db
from .permissions import requires
from .validate import Invalid

bp = Blueprint("users", __name__, url_prefix="/api")

USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
MIN_PASSWORD = 8
# Hashing time grows with the length, so a long post cannot hold a worker.
MAX_PASSWORD = 1024
ADMIN = "admin"


def check_username(name):
    if not isinstance(name, str) or not USERNAME.fullmatch(name):
        raise Invalid("username must be 1 to 64 characters of letters, digits and . _ @ -, starting with a letter or "
                      "digit")


def check_roles(roles):
    """The role names, sorted and once each, or Invalid. Whether they exist is checked against the database."""
    if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r for r in roles):
        raise Invalid("roles must be a list of 1 or more role names")
    return sorted(set(roles))


def check_password(password):
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise Invalid("password must hold %d to %d characters" % (MIN_PASSWORD, MAX_PASSWORD))


def grants_of(cur, roles):
    """The grants of the roles, or Invalid for a role that does not exist."""
    if not roles:
        return frozenset()
    cur.execute("SELECT name FROM roles WHERE name = ANY(%s)", (list(roles),))
    unknown = set(roles) - {r[0] for r in cur.fetchall()}
    if unknown:
        raise Invalid("unknown role %s" % ", ".join(sorted(unknown)))
    cur.execute("SELECT object, action, scope FROM role_permissions WHERE role = ANY(%s)", (list(roles),))
    return frozenset(tuple(r) for r in cur.fetchall())


def roles_of(cur, name):
    cur.execute("SELECT role FROM user_roles WHERE username = %s", (name,))
    return {r[0] for r in cur.fetchall()}


def check_hold(cur, roles):
    """Raise Denied unless the signed-in user holds every grant of the roles."""
    if not permissions.holds_all(g.grants, grants_of(cur, roles)):
        raise permissions.Denied("you can only give or take roles whose permissions you hold: %s"
                                 % ", ".join(sorted(roles)))


@bp.get("/users")
@requires("User", "read")
def list_users():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT u.username, u.created_at, COALESCE(array_agg(r.role ORDER BY r.role) "
                    "FILTER (WHERE r.role IS NOT NULL), '{}') FROM admin_users u "
                    "LEFT JOIN user_roles r ON r.username = u.username GROUP BY u.username ORDER BY u.username")
        rows = cur.fetchall()
    return jsonify(users=[{"username": u, "created_at": at.isoformat() if at else None, "me": u == session["user"],
                           "roles": list(roles)} for u, at, roles in rows])


@bp.post("/users")
@requires("User", "write")
def add_user():
    body = request.get_json(silent=True)
    db = get_db()
    try:
        if not isinstance(body, dict):
            raise Invalid("JSON object required")
        check_username(body.get("username"))
        check_password(body.get("password"))
        roles = check_roles(body.get("roles"))
        with db, db.cursor() as cur:
            check_hold(cur, roles)
            cur.execute("INSERT INTO admin_users (username, password_hash) VALUES (%s, %s) "
                        "ON CONFLICT (username) DO NOTHING RETURNING username",
                        (body["username"], generate_password_hash(body["password"])))
            if cur.fetchone() is None:
                return jsonify(error="user %s exists already" % body["username"]), 409
            cur.executemany("INSERT INTO user_roles (username, role) VALUES (%s, %s)",
                            [(body["username"], r) for r in roles])
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(user=body["username"], roles=roles), 201


@bp.delete("/users/<name>")
@requires("User", "delete")
def delete_user(name):
    # So the last user cannot delete themselves, and nobody locks themselves out by mistake.
    if name == session["user"]:
        return jsonify(error="you cannot delete your own account. Another user can."), 400
    db = get_db()
    with db, db.cursor() as cur:
        check_hold(cur, roles_of(cur, name))
        cur.execute("DELETE FROM admin_users WHERE username = %s", (name,))
        if cur.rowcount == 0:
            return jsonify(error="unknown user"), 404
    return "", 204


@bp.put("/users/<name>/roles")
@requires("User", "write")
def set_roles(name):
    body = request.get_json(silent=True)
    db = get_db()
    try:
        roles = check_roles(body.get("roles") if isinstance(body, dict) else None)
        with db, db.cursor() as cur:
            cur.execute("SELECT 1 FROM admin_users WHERE username = %s FOR UPDATE", (name,))
            if cur.fetchone() is None:
                return jsonify(error="unknown user"), 404
            before = roles_of(cur, name)
            if name == session["user"] and ADMIN in before and ADMIN not in roles:
                return jsonify(error="you cannot take the admin role from yourself. Another admin can."), 400
            check_hold(cur, before ^ set(roles))
            cur.execute("DELETE FROM user_roles WHERE username = %s", (name,))
            cur.executemany("INSERT INTO user_roles (username, role) VALUES (%s, %s)", [(name, r) for r in roles])
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(user=name, roles=roles)


@bp.post("/password")
@requires(None, None)
def change_password():
    """Change the password of the signed-in user. Every other session of the user ends, and this one goes on. A wrong
    current password counts as a failed login, so a stolen session cannot guess it faster than the login form can."""
    body = request.get_json(silent=True)
    try:
        if not isinstance(body, dict) or not isinstance(body.get("current"), str):
            raise Invalid("current and new password required")
        check_password(body.get("new"))
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    user, address, db = session["user"], auth._client(), get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT count(*) FROM login_failures WHERE username = %s AND address IS NOT DISTINCT FROM %s "
                    "AND at > now() - make_interval(mins => %s)", (user, address, auth.FAILURE_MINUTES))
        if cur.fetchone()[0] >= auth.MAX_FAILURES:
            return jsonify(error="too many failed logins for this user, wait %d minutes" % auth.FAILURE_MINUTES), 429
        cur.execute("SELECT password_hash FROM admin_users WHERE username = %s", (user,))
        row = cur.fetchone()
    # 403: a 401 would make the page sign the user out.
    if row is None or not check_password_hash(row[0], body["current"]):
        with db, db.cursor() as cur:
            cur.execute("INSERT INTO login_failures (username, address) VALUES (%s, %s)", (user, address))
        return jsonify(error="the current password is wrong"), 403
    with db, db.cursor() as cur:
        # This session starts again at the same database time, so auth._session_now keeps it.
        cur.execute("UPDATE admin_users SET password_hash = %s, sessions_valid_after = now() WHERE username = %s "
                    "RETURNING extract(epoch FROM now())", (generate_password_hash(body["new"]), user))
        now = float(cur.fetchone()[0])
    session["login_at"] = session["seen_at"] = now
    return jsonify(ok=True)
