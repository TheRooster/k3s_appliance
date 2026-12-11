"""Node inventory API for diskless workers (design doc 5.1 step 3, 5.2).

Workers have no login, so these routes take no session. Only requests that came through the
internal nginx are served: that nginx sets X-Appliance-Listener to "internal" on every request
and the external nginx sets it to "external", so a client cannot choose it.

Every post must come from an address that Kea leased to the MAC the post is about: the internal
nginx passes the client address in X-Real-IP, and Kea's lease4 table maps it to a MAC. A host that
only knows a MAC or a node UUID gets 403.
"""
import ipaddress
import logging
import re
import uuid

from flask import Blueprint, jsonify, request
from psycopg2.extras import Json

from appliance_common import tokens

from .db import get_db

bp = Blueprint("inventory", __name__, url_prefix="/inventory")
log = logging.getLogger(__name__)

MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# Discovery refuses a new MAC while this many nodes wait with no pre-config. Real nodes in
# discovery heartbeat; node_sync deletes a waiting node unseen for 24 hours with no lease.
MAX_PENDING = 256


@bp.before_request
def internal_only():
    if request.headers.get("X-Appliance-Listener") != "internal":
        return jsonify(error="not found"), 404
    return None


def leased_mac(db):
    """The MAC that Kea currently leases the client address to, or None."""
    try:
        ip = ipaddress.IPv4Address(request.headers.get("X-Real-IP", ""))
    except ValueError:
        return None
    with db, db.cursor() as cur:
        cur.execute("SELECT encode(hwaddr, 'hex') FROM lease4 WHERE address = %s AND state = 0 "
                    "AND expire > now()", (int(ip),))
        row = cur.fetchone()
    if row is None or len(row[0]) != 12:
        return None
    return ":".join(row[0][i:i + 2] for i in range(0, 12, 2))


def _not_leased(mac):
    return jsonify(error="this address has no current DHCP lease for %s" % mac), 403


class Invalid(ValueError):
    pass


def _mac(value, field="mac"):
    if not isinstance(value, str):
        raise Invalid("%s must be a MAC address string" % field)
    mac = value.strip().lower().replace("-", ":")
    if not MAC.match(mac):
        raise Invalid("%s is not a MAC address" % field)
    return mac


def _number(body, field, kind):
    if field not in body:
        return None
    value = body[field]
    if isinstance(value, bool) or not isinstance(value, kind) or value < 0:
        raise Invalid("%s must be a non-negative number" % field)
    return value


def parse_discovery(body):
    """Return (mac, hw_facts). Raise Invalid on any bad field."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    if "mac" not in body:
        raise Invalid("mac is required")
    mac = _mac(body["mac"])
    facts = {}
    if "ip" in body:
        try:
            facts["ip"] = str(ipaddress.ip_address(body["ip"]))
        except ValueError:
            raise Invalid("ip is not an IP address")
    for field, kind in (("memory_bytes", int), ("cpu_cores", int), ("cpu_mhz", (int, float))):
        value = _number(body, field, kind)
        if value is not None:
            facts[field] = value
    if "arch" in body:
        if not isinstance(body["arch"], str) or len(body["arch"]) > 32:
            raise Invalid("arch must be a short string")
        facts["arch"] = body["arch"]
    if "disks" in body:
        disks = body["disks"]
        if not isinstance(disks, list) or len(disks) > 64 or not all(isinstance(d, dict) for d in disks):
            raise Invalid("disks must be a list of at most 64 objects")
        facts["disks"] = disks
    if "other_macs" in body:
        others = body["other_macs"]
        if not isinstance(others, list) or len(others) > 32:
            raise Invalid("other_macs must be a list of at most 32 MAC addresses")
        facts["other_macs"] = sorted({_mac(m, "other_macs entry") for m in others} - {mac})
    return mac, facts


@bp.post("/discover")
def discover():
    try:
        mac, facts = parse_discovery(request.get_json(silent=True))
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    if leased_mac(db) != mac:
        return _not_leased(mac)
    with db, db.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM worker_nodes WHERE current_mac = %s), "
                    "(SELECT count(*) FROM worker_nodes WHERE status = 'pre_config' AND pre_config IS NULL)", (mac,))
        known, pending = cur.fetchone()
    if not known and pending >= MAX_PENDING:
        log.warning("discovery of %s refused: %d nodes wait for pre-config", mac, pending)
        return jsonify(error="%d nodes wait for pre-config, new nodes are refused" % pending), 429
    with db, db.cursor() as cur:
        # The unique index on current_mac makes this safe when two posts arrive together.
        cur.execute(
            """INSERT INTO worker_nodes
                 (node_id, current_mac, status, hw_facts, last_seen_at, created_at, updated_at)
               VALUES (%s, %s, 'pre_config', %s, now(), now(), now())
               ON CONFLICT (current_mac) DO UPDATE
                 SET hw_facts = EXCLUDED.hw_facts, last_seen_at = now(), updated_at = now()
               RETURNING node_id, (xmax = 0) AS created""",
            (str(uuid.uuid4()), mac, Json(facts)))
        node_id, created = cur.fetchone()
        cur.execute(
            """INSERT INTO worker_node_mac_history (node_id, mac, associated_at)
               VALUES (%s, %s, now()) ON CONFLICT DO NOTHING""", (node_id, mac))
    return jsonify(node_id=str(node_id), created=created), 201 if created else 200


@bp.post("/heartbeat")
def heartbeat():
    body = request.get_json(silent=True)
    try:
        mac = _mac(body.get("mac") if isinstance(body, dict) else None)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    if leased_mac(db) != mac:
        return _not_leased(mac)
    with db, db.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET last_seen_at = now() WHERE current_mac = %s "
                    "RETURNING node_id", (mac,))
        row = cur.fetchone()
    if row is None:
        return jsonify(error="unknown MAC, post discovery first"), 404
    return jsonify(node_id=str(row[0]))


@bp.post("/complete")
def complete():
    """The bootstrap script ran every step: mark the node active and drop its tokens.
    Only a node with a pre_config can change state, so a stray post cannot activate a new node."""
    body = request.get_json(silent=True)
    try:
        node_id = str(uuid.UUID(body["node_id"])) if isinstance(body, dict) else None
    except (KeyError, ValueError, TypeError):
        node_id = None
    if node_id is None:
        return jsonify(error="node_id must be a UUID"), 400
    db = get_db()
    leased = leased_mac(db)
    with db, db.cursor() as cur:
        cur.execute("SELECT current_mac::text FROM worker_nodes WHERE node_id = %s", (node_id,))
        mac = cur.fetchone()
    if mac is not None and mac[0] != leased:
        return _not_leased(mac[0])
    with db, db.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET status = 'active', updated_at = now() "
                    "WHERE node_id = %s AND pre_config IS NOT NULL RETURNING node_id", (node_id,))
        row = cur.fetchone()
    if row is None:
        return jsonify(error="unknown node or no pre_config"), 404
    tokens.revoke_for_node(db, node_id)
    return jsonify(node_id=node_id, status="active")
