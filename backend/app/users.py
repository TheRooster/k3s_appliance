"""Admin UI users. Every user has the same rights. A signed-in user lists the users, adds one, deletes another, and
changes their own password with the current one. A deleted user's sessions end at their next request, because
auth._session_now finds no row for them. python3 -m app.create_user stays for the install and for a lost password
of the last user. Every /api route needs a session (auth.guard_api)."""
import re

from flask import Blueprint, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from . import auth
from .db import get_db
from .validate import Invalid

bp = Blueprint("users", __name__, url_prefix="/api")

USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
MIN_PASSWORD = 8
# Hashing time grows with the length, so a long post cannot hold a worker.
MAX_PASSWORD = 1024


def check_username(name):
    if not isinstance(name, str) or not USERNAME.fullmatch(name):
        raise Invalid("username must be 1 to 64 characters of letters, digits and . _ @ -, starting with a letter or "
                      "digit")


def check_password(password):
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise Invalid("password must hold %d to %d characters" % (MIN_PASSWORD, MAX_PASSWORD))


@bp.get("/users")
def list_users():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT username, created_at FROM admin_users ORDER BY username")
        rows = cur.fetchall()
    return jsonify(users=[{"username": u, "created_at": at.isoformat() if at else None, "me": u == session["user"]}
                          for u, at in rows])


@bp.post("/users")
def add_user():
    body = request.get_json(silent=True)
    try:
        if not isinstance(body, dict):
            raise Invalid("JSON object required")
        check_username(body.get("username"))
        check_password(body.get("password"))
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("INSERT INTO admin_users (username, password_hash) VALUES (%s, %s) "
                    "ON CONFLICT (username) DO NOTHING RETURNING username",
                    (body["username"], generate_password_hash(body["password"])))
        if cur.fetchone() is None:
            return jsonify(error="user %s exists already" % body["username"]), 409
    return jsonify(user=body["username"]), 201


@bp.delete("/users/<name>")
def delete_user(name):
    # So the last user cannot delete themselves, and nobody locks themselves out by mistake.
    if name == session["user"]:
        return jsonify(error="you cannot delete your own account. Another user can."), 400
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("DELETE FROM admin_users WHERE username = %s", (name,))
        if cur.rowcount == 0:
            return jsonify(error="unknown user"), 404
    return "", 204


@bp.post("/password")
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
