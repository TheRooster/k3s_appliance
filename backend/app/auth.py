"""Who may call a route. guard_api covers every path under /api/: a request that changes something
must come from a page of this origin, and every route except login needs a session. internal_only
keeps worker routes on the internal listener.

A session ends SESSION_HOURS after login, or IDLE_MINUTES after its last request, whichever
comes first. Logout, and a password change with create_user, end every session of that user:
both set admin_users.sessions_valid_after, and a session that started before it is refused.
A username with MAX_FAILURES failed logins in the last FAILURE_MINUTES gets 429 until the
count drops. The external nginx also limits login posts per client address."""
import ipaddress
import time

from flask import Blueprint, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db

bp = Blueprint("api", __name__, url_prefix="/api")

SESSION_HOURS = 8
IDLE_MINUTES = 30
MAX_FAILURES = 20
FAILURE_MINUTES = 15

# A hash to compare against when the user does not exist, so timing does not reveal valid names.
_DUMMY = generate_password_hash("not a real password")


def _expired():
    now = time.time()
    login_at, seen_at = session.get("login_at", 0), session.get("seen_at", 0)
    if now - login_at > SESSION_HOURS * 3600 or now - seen_at > IDLE_MINUTES * 60:
        return True
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT extract(epoch FROM sessions_valid_after) FROM admin_users WHERE username = %s",
                    (session["user"],))
        row = cur.fetchone()
    return row is None or (row[0] is not None and login_at < float(row[0]))


def same_origin():
    """True when the browser says that a page of this origin sent the request. SameSite=Strict still
    sends the cookie from another port of the same host, so the cookie alone does not show this."""
    return (request.headers.get("Sec-Fetch-Site") == "same-origin"
            or request.headers.get("Origin") == "https://" + request.host)


def guard_api():
    """before_request of the app. A new /api blueprint gets these checks without code of its own."""
    if not request.path.startswith("/api/"):
        return None
    if request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin():
        return jsonify(error="cross-origin request refused"), 403
    if request.path == "/api/login":
        return None
    if "user" not in session:
        return jsonify(error="authentication required"), 401
    if _expired():
        session.clear()
        return jsonify(error="session expired, sign in again"), 401
    session["seen_at"] = time.time()
    return None


def internal_only():
    """before_request of the worker blueprints. The internal nginx sets X-Appliance-Listener to
    "internal" and the external nginx sets it to "external", so a client cannot choose it."""
    if request.headers.get("X-Appliance-Listener") != "internal":
        return jsonify(error="not found"), 404
    return None


def _client():
    """The client address the external nginx passed, or None."""
    try:
        return str(ipaddress.ip_address(request.headers.get("X-Forwarded-For", "")))
    except ValueError:
        return None


@bp.post("/login")
def login():
    body = request.get_json(silent=True) or {}
    username, password = body.get("username"), body.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify(error="username and password required"), 400
    if len(username) > 64:
        return jsonify(error="invalid credentials"), 401
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT count(*) FROM login_failures WHERE username = %s "
                    "AND at > now() - make_interval(mins => %s)", (username, FAILURE_MINUTES))
        failures = cur.fetchone()[0]
        cur.execute("SELECT password_hash FROM admin_users WHERE username = %s", (username,))
        row = cur.fetchone()
    if failures >= MAX_FAILURES:
        return jsonify(error="too many failed logins for this user, wait %d minutes" % FAILURE_MINUTES), 429
    ok = check_password_hash(row[0] if row else _DUMMY, password)
    if not (row and ok):
        with db, db.cursor() as cur:
            cur.execute("INSERT INTO login_failures (username, address) VALUES (%s, %s)", (username, _client()))
            cur.execute("DELETE FROM login_failures WHERE at < now() - interval '1 day'")
        return jsonify(error="invalid credentials"), 401
    session.clear()
    session["user"] = username
    session["login_at"] = session["seen_at"] = time.time()
    session.permanent = True
    return jsonify(user=username)


@bp.post("/logout")
def logout():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("UPDATE admin_users SET sessions_valid_after = now() WHERE username = %s", (session["user"],))
    session.clear()
    return jsonify(ok=True)


@bp.get("/me")
def me():
    return jsonify(user=session["user"])


@bp.route("/<path:_rest>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def not_found(_rest):
    return jsonify(error="not found"), 404
