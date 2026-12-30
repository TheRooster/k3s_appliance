"""Who may call a route. guard_api covers every path under /api/: a request that changes something
must come from a page of this origin, and every route except login needs a session. internal_only
keeps worker routes on the internal listener.

A session ends SESSION_HOURS after login, or IDLE_MINUTES after its last request, whichever
comes first. Logout, and a password change with create_user, end every session of that user:
both set admin_users.sessions_valid_after, and a session that started before it is refused. A password change on
the Admin page (users.change_password) ends every other session of the user.
A client address with MAX_FAILURES failed logins for one username in the last FAILURE_MINUTES
gets 429 until the count drops. The external nginx also limits login posts per client address."""
import ipaddress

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


def _session_now():
    """The database time when the session is still valid, else None. Every time of a session comes from
    that one clock, so the clocks of the admin nodes do not matter."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT extract(epoch FROM now()), extract(epoch FROM sessions_valid_after) "
                    "FROM admin_users WHERE username = %s", (session["user"],))
        row = cur.fetchone()
    if row is None:
        return None
    now, valid_after = float(row[0]), row[1]
    login_at, seen_at = session.get("login_at", 0), session.get("seen_at", 0)
    if now - login_at > SESSION_HOURS * 3600 or now - seen_at > IDLE_MINUTES * 60:
        return None
    if valid_after is not None and login_at < float(valid_after):
        return None
    return now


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
    now = _session_now()
    if now is None:
        session.clear()
        return jsonify(error="session expired, sign in again"), 401
    session["seen_at"] = now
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
    db, address = get_db(), _client()
    with db, db.cursor() as cur:
        # One attempt at a time per username and address, so parallel posts cannot all pass the count.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("login %s %s" % (username, address),))
        cur.execute("SELECT count(*) FROM login_failures WHERE username = %s AND address IS NOT DISTINCT FROM %s "
                    "AND at > now() - make_interval(mins => %s)", (username, address, FAILURE_MINUTES))
        if cur.fetchone()[0] >= MAX_FAILURES:
            return jsonify(error="too many failed logins for this user, wait %d minutes" % FAILURE_MINUTES), 429
        # Recorded as a failure now, and removed again when the password is right.
        cur.execute("INSERT INTO login_failures (username, address) VALUES (%s, %s) RETURNING ctid",
                    (username, address))
        attempt = cur.fetchone()[0]
        cur.execute("SELECT password_hash, extract(epoch FROM now()) FROM admin_users WHERE username = %s",
                    (username,))
        row = cur.fetchone()
    ok = check_password_hash(row[0] if row else _DUMMY, password)
    with db, db.cursor() as cur:
        if row and ok:
            cur.execute("DELETE FROM login_failures WHERE ctid = %s::tid", (attempt,))
        cur.execute("DELETE FROM login_failures WHERE at < now() - interval '1 day'")
    if not (row and ok):
        return jsonify(error="invalid credentials"), 401
    session.clear()
    session["user"] = username
    session["login_at"] = session["seen_at"] = float(row[1])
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
