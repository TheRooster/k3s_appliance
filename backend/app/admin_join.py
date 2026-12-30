"""Admin node join (join path plan, task J1).

The admin UI issues a join command: a reserved address in the admin block, the appliance SSH
public key and a token valid 15 minutes. The new node posts the token, its hostname, internal
interface and SSH host key to /admin-join/request on the internal nginx. The first request binds
the token to that host key. The operator confirms the request in the UI, and the root service
k8s-admin-join on the issuing node (the controller) runs the play. This backend never reads a secret:
it stores only the sha256 of each token.
"""
import base64
import hashlib
import ipaddress
import re
import secrets

import psycopg2.errors
from flask import Blueprint, current_app, jsonify, request, session

from appliance_common import JOIN_CHANNEL, node_id

from . import auth, inventory, leases, queue
from .db import get_db
from .nodes import vendor
from .permissions import requires
from .validate import HOSTNAME, Invalid

TOKEN_MINUTES = 15
IFACE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
HOST_KEY = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]+={0,2}$")
# Lock id for address reservation and for admin removals, so two requests never act on the same count.
RESERVE_LOCK = 0x4a4f494e

ui = Blueprint("admin_nodes", __name__, url_prefix="/api/admin-nodes")
node = Blueprint("admin_join", __name__, url_prefix="/admin-join")
node.before_request(auth.internal_only)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def fingerprint(host_key):
    """OpenSSH SHA256 fingerprint of a public key line, as ssh-keygen -lf prints it."""
    blob = base64.b64decode(host_key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _pubkey():
    with open(current_app.config["APPLIANCE_SSH_PUBKEY"]) as f:
        return f.read().strip()


def _join_row(r):
    keys = ("join_id", "address", "state", "hostname", "ssh_host_key", "created_at", "expires_at",
            "confirmed_by", "progress", "message", "expired")
    out = dict(zip(keys, r))
    out["fingerprint"] = fingerprint(out.pop("ssh_host_key")) if out["ssh_host_key"] else None
    for k in ("created_at", "expires_at"):
        out[k] = out[k].isoformat()
    return out


JOIN_COLUMNS = ("join_id, host(address), state, hostname, ssh_host_key, created_at, expires_at, "
                "confirmed_by, progress, message, expires_at <= now()")


def hardware(raw):
    """(mac, facts, vendor) of an admin node from what its k8s-node-sync wrote. The worker discovery parser checks
    the facts and names the GPUs, so both kinds of node show the same fields. Facts that fail the check show as none."""
    try:
        mac, facts = inventory.parse_discovery(raw)
    except inventory.Invalid:
        return None, {}, None
    if isinstance(raw.get("os"), str) and inventory.MODEL.match(raw["os"]):
        facts["os"] = raw["os"]
    return mac, facts, vendor(mac)


# The columns of an admin node row, for the list and the node page.
ADMIN_COLUMNS = ("node_id, hostname, host(internal_ip), internal_iface, vrrp_priority, ssh_host_key, joined_at, "
                 "hw_facts, hw_checked_at")


def _admin_row(r):
    mac, facts, made_by = hardware(r[7] or {})
    return {"node_id": r[0], "hostname": r[1], "internal_ip": r[2], "internal_iface": r[3], "vrrp_priority": r[4],
            "fingerprint": fingerprint(r[5]), "joined_at": r[6].isoformat(), "mac": mac, "vendor": made_by,
            "hw_facts": facts, "seen_at": r[8].isoformat() if r[8] else None}


@ui.get("")
@requires("AdminNode", "read")
def list_admin_nodes():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s FROM admin_nodes ORDER BY internal_ip" % ADMIN_COLUMNS)
        nodes = [_admin_row(r) for r in cur.fetchall()]
        # Joins of the last day, so a finished or failed join stays visible for a while.
        cur.execute("SELECT %s FROM admin_join_tokens WHERE created_at > now() - interval '1 day' "
                    "ORDER BY join_id DESC" % JOIN_COLUMNS)
        joins = [_join_row(r) for r in cur.fetchall()]
        # A cleanup's target is a join id: the row shows that join's hostname.
        cur.execute("SELECT o.op_id, CASE WHEN o.kind = 'cleanup_join' THEN 'join ' || o.target || ' (' || "
                    "coalesce(j.hostname, '?') || ')' ELSE o.target END, o.force, o.controller, o.state, o.progress, "
                    "o.message FROM node_ops o LEFT JOIN admin_join_tokens j ON o.kind = 'cleanup_join' "
                    "AND j.join_id::text = o.target WHERE o.kind IN ('remove_admin', 'cleanup_join') "
                    "AND o.created_at > now() - interval '1 day' ORDER BY o.op_id DESC")
        ops = [dict(zip(("op_id", "node_id", "force", "controller", "state", "progress", "message"), r))
               for r in cur.fetchall()]
    return jsonify(nodes=nodes, joins=joins, ops=ops)


@ui.get("/<node>")
@requires("AdminNode", "read")
def get_admin_node(node):
    """One admin node for the node page: its row, whether it is the last one, and its last 20 operations."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s, (SELECT count(*) FROM admin_nodes) FROM admin_nodes WHERE node_id = %%s"
                    % ADMIN_COLUMNS, (node,))
        r = cur.fetchone()
        if r is None:
            return jsonify(error="unknown admin node"), 404
        cur.execute("SELECT op_id, kind, state, progress, message, created_by, created_at FROM node_ops "
                    "WHERE kind = 'remove_admin' AND target = %s ORDER BY op_id DESC LIMIT 20", (node,))
        ops = [dict(zip(("op_id", "kind", "state", "progress", "message", "created_by"), o[:6]),
                    created_at=o[6].isoformat()) for o in cur.fetchall()]
    return jsonify(node=_admin_row(r), last=r[9] == 1, ops=ops)


@ui.post("/join/<int:join_id>/cleanup")
@requires("AdminNode", "write")
def cleanup_join(join_id):
    """Queue the cleanup of a failed join's node (deprovision plan D4). With force, the operator
    states that the node is powered off: {"force": true, "confirm": "<hostname> is powered off"}."""
    body = request.get_json(silent=True) or {}
    force = body.get("force") is True
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT hostname, state FROM admin_join_tokens WHERE join_id = %s", (join_id,))
        join = cur.fetchone()
        cur.execute("SELECT 1 FROM admin_nodes WHERE node_id = %s", (join[0] if join else None,))
        is_admin = cur.fetchone() is not None
    if join is None or join[0] is None:
        return jsonify(error="no join request with this id"), 404
    if join[1] != "failed":
        return jsonify(error="only a failed join is cleaned up, this one is %s" % join[1]), 409
    if is_admin:
        return jsonify(error="%s is an admin node, remove it instead" % join[0]), 409
    if force and body.get("confirm") != "%s is powered off" % join[0]:
        return jsonify(error='a forced cleanup needs "confirm": "%s is powered off"' % join[0]), 400
    try:
        with db, db.cursor() as cur:
            # Any admin node's join service may take it, except the half-joined node itself.
            op_id = queue.insert_op(cur, "cleanup_join", str(join_id), session["user"], force)
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="a cleanup of join %d is already queued or running" % join_id), 409
    return jsonify(op_id=op_id, join_id=join_id, hostname=join[0], state="requested"), 202


@ui.post("/<node>/remove")
@requires("AdminNode", "delete")
def remove_admin_node(node):
    """Queue the removal of an admin node (deprovision plan D2, D3). With force, the operator states
    that the node is powered off: {"force": true, "confirm": "<node> is powered off"}."""
    body = request.get_json(silent=True) or {}
    force = body.get("force") is True
    if force and body.get("confirm") != "%s is powered off" % node:
        return jsonify(error='a forced removal needs "confirm": "%s is powered off"' % node), 400
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT node_id, vrrp_priority FROM admin_nodes ORDER BY vrrp_priority DESC, node_id")
        nodes = cur.fetchall()
    if node not in [n[0] for n in nodes]:
        return jsonify(error="unknown admin node"), 404
    if len(nodes) == 1:
        return jsonify(error="%s is the last admin node" % node), 409
    try:
        with db, db.cursor() as cur:
            # Counted under a lock, so two requests cannot together remove every admin node.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (RESERVE_LOCK,))
            cur.execute("SELECT (SELECT count(*) FROM admin_nodes) - (SELECT count(*) FROM node_ops "
                        "WHERE kind = 'remove_admin' AND state IN ('requested', 'running') AND target <> %s)", (node,))
            if cur.fetchone()[0] <= 1:
                return jsonify(error="other removals are queued, %s would be the last admin node" % node), 409
            # Any other admin node's join service may take it. A node never runs its own removal.
            op_id = queue.insert_op(cur, "remove_admin", node, session["user"], force)
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="a removal of %s is already queued or running" % node), 409
    return jsonify(op_id=op_id, node_id=node, state="requested"), 202


def next_free_address(cur, cidr):
    """Lowest address in the admin block that no admin node holds and no live join has reserved."""
    net = ipaddress.ip_network(cidr)
    cur.execute(
        """SELECT host(internal_ip) FROM admin_nodes
           UNION SELECT host(address) FROM admin_join_tokens
           WHERE state IN ('confirmed', 'running')
              OR (state IN ('issued', 'requested', 'failed') AND expires_at > now())""")
    taken = {r[0] for r in cur.fetchall()}
    for n in range(leases.ADMIN_FIRST, leases.ADMIN_LAST + 1):
        addr = str(net.network_address + n)
        if addr not in taken:
            return addr
    return None


@ui.post("/join")
@requires("AdminNode", "write")
def issue_join():
    cfg = current_app.config
    token = secrets.token_urlsafe(32)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (RESERVE_LOCK,))
        address = next_free_address(cur, cfg["INTERNAL_CIDR"])
        if address is None:
            return jsonify(error="no free address left in the admin block (.3 to .32)"), 409
        cur.execute(
            """INSERT INTO admin_join_tokens (token_hash, address, controller, created_by, expires_at)
               VALUES (%s, %s, %s, %s, now() + make_interval(mins => %s)) RETURNING join_id, expires_at""",
            (token_hash(token), address, node_id(current_app.config["NODE_ID_FILE"]), session["user"], TOKEN_MINUTES))
        join_id, expires = cur.fetchone()
    prefix = ipaddress.ip_network(cfg["INTERNAL_CIDR"]).prefixlen
    # echo is a shell builtin, so the token shows in no process list.
    command = ("echo '%s' | sudo bash installer/install.sh --mode join --peer %s --address %s/%d --pubkey '%s' "
               "--token -" % (token, cfg["INTERNAL_IP"], address, prefix, _pubkey()))
    return jsonify(join_id=join_id, address=address, expires_at=expires.isoformat(), command=command), 201


@ui.post("/join/<int:join_id>/confirm")
@requires("AdminNode", "write")
def confirm_join(join_id):
    """The operator checked hostname and fingerprint. Wake the controller's join service."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("UPDATE admin_join_tokens SET state = 'confirmed', confirmed_by = %s, confirmed_at = now(), "
                    "updated_at = now() WHERE join_id = %s AND state = 'requested' AND expires_at > now() "
                    "RETURNING controller", (session["user"], join_id))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="no pending request with this id, or the token expired"), 409
        cur.execute("SELECT pg_notify(%s, %s)", (JOIN_CHANNEL, row[0]))
    return jsonify(join_id=join_id, state="confirmed")


def parse_request(body):
    """Return (token, hostname, address, iface, host_key). Raise Invalid on a bad field."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    token, hostname, address = body.get("token"), body.get("hostname"), body.get("address")
    iface, host_key = body.get("internal_iface"), body.get("ssh_host_key")
    if not isinstance(token, str) or not token:
        raise Invalid("token is required")
    if not isinstance(hostname, str) or not HOSTNAME.match(hostname):
        raise Invalid("hostname must be one lowercase DNS label")
    if not isinstance(iface, str) or not IFACE.match(iface):
        raise Invalid("internal_iface is not an interface name")
    if not isinstance(host_key, str):
        raise Invalid("ssh_host_key is required")
    if not isinstance(body.get("os"), str) or not body["os"].strip():
        raise Invalid("os is required: the distribution id and major release of the joining node")
    host_key = " ".join(host_key.split()[:2])
    if not HOST_KEY.match(host_key):
        raise Invalid("ssh_host_key must be an ssh-ed25519 public key")
    try:
        fingerprint(host_key)
        address = str(ipaddress.ip_address(address))
    except (ValueError, TypeError):
        raise Invalid("address or ssh_host_key is malformed") from None
    return token, hostname, address, iface, host_key


def os_release(path="/etc/os-release"):
    """Distribution id and major release of this node, e.g. "debian 12" (same form as join.sh sends)."""
    info = {}
    with open(path) as f:
        for line in f:
            k, _, v = line.strip().partition("=")
            info[k] = v.strip('"')
    return "%s %s" % (info.get("ID", "unknown"), info.get("VERSION_ID", "").split(".")[0])


# One answer for a wrong, expired and finished token, so a caller learns nothing about which.
REFUSED = ({"error": "token refused"}, 403)


@node.post("/request")
def join_request():
    """Record a join request. With "check": true, run every check and record nothing (install.sh --check)."""
    body = request.get_json(silent=True)
    try:
        token, hostname, address, iface, host_key = parse_request(body)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    check = body.get("check") is True
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT join_id, host(address), state, ssh_host_key FROM admin_join_tokens "
                    "WHERE token_hash = %s AND expires_at > now() FOR UPDATE", (token_hash(token),))
        row = cur.fetchone()
        if row is None or row[2] == "done":
            return jsonify(REFUSED[0]), REFUSED[1]
        join_id, reserved, state, bound_key = row
        if bound_key is not None and bound_key != host_key:
            return jsonify(error="token is bound to another host"), 403
        if address != reserved:
            return jsonify(error="address %s differs from the reserved address %s" % (address, reserved)), 400
        cur.execute("SELECT 1 FROM admin_nodes WHERE hostname = %s OR node_id = %s", (hostname, hostname))
        if cur.fetchone():
            return jsonify(error="an admin node named %s exists already" % hostname), 409
        cur.execute("SELECT 1 FROM worker_nodes WHERE label = %s", (hostname,))
        if cur.fetchone():
            return jsonify(error="a worker named %s exists already" % hostname), 409
        cur.execute("SELECT count(*) FROM admin_nodes")
        members = cur.fetchone()[0]
        # Postgres, Kea and etcd versions come from the distribution, and Patroni replicates only
        # between equal Postgres majors. So every admin node runs one distribution and major release.
        mine = os_release()
        if body["os"].strip() != mine:
            return jsonify(error="this cluster runs %s. A joining node must run the same distribution and major "
                                 "release, this one runs %s" % (mine, body["os"].strip())), 409
        if check:
            return jsonify(join_id=join_id, state=state, fingerprint=fingerprint(host_key), check="ok",
                           admin_nodes=members)
        if state in ("confirmed", "running"):
            return jsonify(join_id=join_id, state=state, fingerprint=fingerprint(host_key), admin_nodes=members)
        # issued, requested or failed: record the (new) request. A retry needs a new confirmation.
        cur.execute("UPDATE admin_join_tokens SET state = 'requested', hostname = %s, internal_iface = %s, "
                    "ssh_host_key = %s, requested_at = now(), confirmed_by = NULL, confirmed_at = NULL, "
                    "progress = NULL, message = NULL, updated_at = now() WHERE join_id = %s",
                    (hostname, iface, host_key, join_id))
    return jsonify(join_id=join_id, state="requested", fingerprint=fingerprint(host_key),
                   admin_nodes=members), 202


@node.get("/status")
def join_status():
    """Progress for the wrapper. The token goes in a header, so it stays out of access logs.
    It works after expiry: a join that started in time may run longer than 15 minutes."""
    token = request.headers.get("X-Join-Token", "")
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT state, progress, message, expires_at <= now() FROM admin_join_tokens "
                    "WHERE token_hash = %s AND ssh_host_key IS NOT NULL", (token_hash(token),))
        row = cur.fetchone()
    if row is None:
        return jsonify(REFUSED[0]), REFUSED[1]
    return jsonify(state=row[0], progress=row[1], message=row[2], expired=row[3])
