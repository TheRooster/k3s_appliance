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

from flask import Blueprint, Response, jsonify, request
from psycopg2.extras import Json

from appliance_common import tokens

from . import auth, leases, pci, sshkeys
from .db import get_db
from .validate import DISK, MAC, Invalid

bp = Blueprint("inventory", __name__, url_prefix="/inventory")
log = logging.getLogger(__name__)

# Discovery refuses a new MAC while this many nodes wait with no pre-config. Real nodes in
# discovery heartbeat; node_sync deletes a waiting node unseen for 24 hours with no lease.
MAX_PENDING = 256


bp.before_request(auth.internal_only)


def _not_leased(mac):
    return jsonify(error="this address has no current DHCP lease for %s" % mac), 403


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


# A filesystem UUID, serial or WWN as discover.sh sends it: letters, digits and . _ - only.
DISK_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
DISK_KINDS = ("disk", "partition", "lvm", "raid")
# A server with 24 disks of 4 partitions each, and the LVM volumes and RAID arrays on top.
MAX_DISK_ENTRIES = 256
MODEL = re.compile(r"^[ -~]{1,128}$")
# Where an admin node has the device mounted. Workers in discovery mount nothing and leave it out.
MOUNTPOINT = re.compile(r"^/[ -~]{0,255}$")


def parse_disk(d):
    """One disk of a discovery post. Each field the node cannot read is left out."""
    if not isinstance(d, dict) or not isinstance(d.get("name"), str) or not DISK.fullmatch(d["name"]):
        raise Invalid("each disk needs a name such as sda")
    out = {"name": d["name"]}
    if "size_bytes" in d:
        out["size_bytes"] = _number(d, "size_bytes", int)
    for field in ("rotational", "ptable", "held"):
        if field in d:
            if not isinstance(d[field], bool):
                raise Invalid("%s must be true or false" % field)
            out[field] = d[field]
    # kind and parent are left out by nodes that only know disks, and then the entry is a disk.
    if "kind" in d:
        if d["kind"] not in DISK_KINDS:
            raise Invalid("disk kind must be one of: %s" % ", ".join(DISK_KINDS))
        out["kind"] = d["kind"]
    if "parent" in d:
        if not isinstance(d["parent"], str) or not DISK.fullmatch(d["parent"]):
            raise Invalid("disk parent must be a device name such as sda")
        out["parent"] = d["parent"]
    for field in ("uuid", "partuuid", "lv", "md_uuid", "fstype", "serial", "wwn"):
        if field in d:
            if not isinstance(d[field], str) or not DISK_ID.match(d[field]):
                raise Invalid("disk %s must be 1 to 128 characters of letters, digits, . _ -" % field)
            out[field] = d[field]
    if "mountpoint" in d:
        if not isinstance(d["mountpoint"], str) or not MOUNTPOINT.match(d["mountpoint"]):
            raise Invalid("disk mountpoint must be an absolute path of printable characters")
        out["mountpoint"] = d["mountpoint"]
    return out


SSH_STATES = ("installing", "no-keys", "ready")
HOST_KEY = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")


def parse_ssh(value):
    """The SSH facts of a pre-config node: state, whether the disk tools are installed, the host key fingerprint."""
    if not isinstance(value, dict) or value.get("state") not in SSH_STATES or not isinstance(value.get("tools"), bool):
        raise Invalid("ssh needs a state (%s) and tools (true or false)" % ", ".join(SSH_STATES))
    out = {"state": value["state"], "tools": value["tools"]}
    if "host_key" in value:
        if not isinstance(value["host_key"], str) or not HOST_KEY.match(value["host_key"]):
            raise Invalid("ssh host_key must be a SHA256 fingerprint")
        out["host_key"] = value["host_key"]
    return out


def parse_gpu(g):
    """One PCI display adapter. The node sends its slot and ids. The name and the discrete flag come from here."""
    if (not isinstance(g, dict) or not isinstance(g.get("slot"), str) or not pci.SLOT.match(g["slot"])
            or not all(isinstance(g.get(k), str) and pci.HEX4.match(g[k]) for k in ("vendor_id", "device_id"))):
        raise Invalid("each gpu needs a PCI slot such as 0000:01:00.0 and 4 digit hex vendor_id and device_id")
    out = {"slot": g["slot"], "vendor_id": g["vendor_id"], "device_id": g["device_id"],
           "discrete": pci.is_discrete(g["slot"], g["vendor_id"])}
    make, model = pci.lookup(g["vendor_id"], g["device_id"])
    if make:
        out["make"] = make
    if model:
        out["model"] = model
    return out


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
            raise Invalid("ip is not an IP address") from None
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
        if not isinstance(disks, list) or len(disks) > MAX_DISK_ENTRIES:
            raise Invalid("disks must be a list of at most %d objects" % MAX_DISK_ENTRIES)
        facts["disks"] = [parse_disk(d) for d in disks]
    if "gpus" in body:
        gpus = body["gpus"]
        if not isinstance(gpus, list) or len(gpus) > 8:
            raise Invalid("gpus must be a list of at most 8 objects")
        facts["gpus"] = [parse_gpu(g) for g in gpus]
    if "ssh" in body:
        facts["ssh"] = parse_ssh(body["ssh"])
    if "model" in body:
        if not isinstance(body["model"], str) or not MODEL.match(body["model"]):
            raise Invalid("model must be 1 to 128 printable characters")
        facts["model"] = body["model"]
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
    if leases.leased_mac(db) != mac:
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
    if leases.leased_mac(db) != mac:
        return _not_leased(mac)
    with db, db.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET last_seen_at = now() WHERE current_mac = %s "
                    "RETURNING node_id", (mac,))
        row = cur.fetchone()
    if row is None:
        return jsonify(error="unknown MAC, post discovery first"), 404
    return jsonify(node_id=str(row[0]))


@bp.get("/ssh-keys")
def ssh_keys():
    """The public keys that may log in to a worker that waits for pre-config, as authorized_keys text. Public keys
    are no secret, so any address with a DHCP lease gets them. A discovery boot starts sshd only for a text with a
    line."""
    db = get_db()
    if leases.leased_mac(db) is None:
        return jsonify(error="this address has no current DHCP lease"), 403
    with db, db.cursor() as cur:
        cur.execute("SELECT label, public_key FROM worker_ssh_keys ORDER BY label")
        text = sshkeys.authorized_keys(cur.fetchall())
    return Response(text, mimetype="text/plain", headers={"Cache-Control": "no-store"})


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
    leased = leases.leased_mac(db)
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
