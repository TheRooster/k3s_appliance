"""Pre-config API for the admin UI (design doc 5.1 steps 4 and 6). Every route needs a session.

The reboot action opens a TCP connection to the node's netcat listener, which runs
`nc -l -e /sbin/reboot`. Workers report their own IP, so the target is limited to the
DHCP pool of the internal network and to the one configured listener port.
"""
import csv
import functools
import ipaddress
import os
import posixpath
import socket
import uuid

import psycopg2.errors
from flask import Blueprint, current_app, jsonify, request, session
from psycopg2.extras import Json

from appliance_common import JOIN_CHANNEL, tokens

from . import auth, bootstrap, inventory
from .db import get_db

bp = Blueprint("nodes", __name__, url_prefix="/api/nodes")
bp.before_request(auth.require_login)

OS_CHOICES = ("alpine",)           # design doc 1: v1 targets Alpine only
FS_CHOICES = ("ext4", "xfs")
COLUMNS = ("node_id, current_mac, label, status, hw_facts, pre_config, last_seen_at, created_at, updated_at, "
           "k8s_ready, k8s_ready_changed_at")


# IEEE MAC prefix registry: oui.csv from ieee-data (Debian family) or oui.txt from hwdata (EL9).
# Without either, vendors show as unknown.
OUI_CSV = "/usr/share/ieee-data/oui.csv"
OUI_TXT = "/usr/share/hwdata/oui.txt"


@functools.lru_cache(maxsize=1)
def _ouis():
    if os.path.exists(OUI_CSV):
        with open(OUI_CSV, newline="", encoding="utf-8", errors="replace") as f:
            return {r[1].upper(): r[2] for r in csv.reader(f) if len(r) > 2 and len(r[1]) == 6}
    if os.path.exists(OUI_TXT):
        # Lines like "000000     (base 16)\t\tXEROX CORPORATION".
        with open(OUI_TXT, encoding="utf-8", errors="replace") as f:
            return {line[:6].upper(): line.split("\t")[-1].strip() for line in f if "(base 16)" in line}
    return {}


def vendor(mac):
    """The registered vendor of a MAC. A locally administered MAC (bit 1 of the first byte) is
    set by software, as virtual machines and randomized MACs are, so it names no vendor."""
    if int(mac[:2], 16) & 2:
        return "locally administered, no vendor"
    return _ouis().get(mac.replace(":", "")[:6].upper(), "unknown vendor")


def _row(r):
    keys = [c.strip() for c in COLUMNS.split(",")]
    out = dict(zip(keys, r))
    for k in ("node_id", "current_mac"):
        out[k] = str(out[k])
    out["vendor"] = vendor(out["current_mac"])
    for k in ("last_seen_at", "created_at", "updated_at", "k8s_ready_changed_at"):
        out[k] = out[k].isoformat() if out[k] else None
    return out


def _node_id(value):
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


class Invalid(ValueError):
    pass


def parse_pre_config(body, disks):
    """Validate the operator's pre-config. disks is the list of disk names the node reported."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    os_name = body.get("os")
    if os_name not in OS_CHOICES:
        raise Invalid("os must be one of: %s" % ", ".join(OS_CHOICES))
    mounts = body.get("mounts", [])
    if not isinstance(mounts, list) or len(mounts) > 64:
        raise Invalid("mounts must be a list of at most 64 entries")
    clean, seen_disks, seen_points = [], set(), set()
    for m in mounts:
        if not isinstance(m, dict):
            raise Invalid("each mount must be an object")
        disk, point, fs = m.get("disk"), m.get("mountpoint"), m.get("fstype", "ext4")
        if disk not in disks:
            raise Invalid("disk %r was not reported by the node" % (disk,))
        if not isinstance(point, str) or point.startswith("//") or posixpath.normpath(point) != point or not point.startswith("/"):
            raise Invalid("mountpoint must be a normalized absolute path")
        if fs not in FS_CHOICES:
            raise Invalid("fstype must be one of: %s" % ", ".join(FS_CHOICES))
        if disk in seen_disks or point in seen_points:
            raise Invalid("each disk and each mountpoint may appear once")
        seen_disks.add(disk), seen_points.add(point)
        clean.append({"disk": disk, "mountpoint": point, "fstype": fs})
    return {"os": os_name, "mounts": clean}


def _disk_names(hw):
    return {d.get("name") for d in (hw or {}).get("disks", []) if isinstance(d, dict)}


@bp.get("")
def list_nodes():
    status = request.args.get("status")
    db = get_db()
    with db.cursor() as cur:
        if status:
            cur.execute("SELECT %s FROM worker_nodes WHERE status = %%s ORDER BY created_at" % COLUMNS, (status,))
        else:
            cur.execute("SELECT %s FROM worker_nodes ORDER BY created_at" % COLUMNS)
        nodes = [_row(r) for r in cur.fetchall()]
        # Worker removals of the last day, so a finished or failed one stays visible for a while.
        cur.execute("SELECT op_id, target, state, progress, message, created_at FROM node_ops "
                    "WHERE kind = 'remove_worker' AND created_at > now() - interval '1 day' ORDER BY op_id DESC")
        ops = [dict(zip(("op_id", "node_id", "state", "progress", "message"), r[:5]), created_at=r[5].isoformat())
               for r in cur.fetchall()]
        cur.execute("SELECT count(*) FILTER (WHERE status = 'pre_config' AND pre_config IS NULL), "
                    "count(*) FILTER (WHERE created_at > now() - interval '1 hour') FROM worker_nodes")
        pending, last_hour = cur.fetchone()
    discovery = {"pending": pending, "max_pending": inventory.MAX_PENDING, "new_last_hour": last_hour}
    return jsonify(nodes=nodes, ops=ops, discovery=discovery)


@bp.put("/<node>/pre-config")
def set_pre_config(node):
    node_id = _node_id(node)
    body = request.get_json(silent=True)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT hw_facts FROM worker_nodes WHERE node_id = %s FOR UPDATE", (node_id,))
        row = cur.fetchone() if node_id else None
        if row is None:
            return jsonify(error="unknown node"), 404
        try:
            pre = parse_pre_config(body, _disk_names(row[0]))
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
        # status stays as it is: only the reboot and boot flow move a node on.
        cur.execute("UPDATE worker_nodes SET pre_config = %s, updated_at = now() "
                    "WHERE node_id = %s RETURNING " + COLUMNS, (Json(pre), node_id))
        return jsonify(node=_row(cur.fetchone()))


def reboot_target(address, cidr, port):
    """Return (ip, port) to connect to, or raise Invalid."""
    try:
        ip = ipaddress.ip_address(address)
        net = ipaddress.ip_network(cidr)
    except (ValueError, TypeError):
        raise Invalid("node has no current DHCP lease")
    # The pool starts at .33. The lower addresses belong to the admin nodes and the VIP.
    if ip not in net or int(ip) < int(net.network_address) + 33:
        raise Invalid("leased IP %s is outside the worker address pool" % ip)
    return str(ip), port


@bp.post("/<node>/reboot")
def reboot(node):
    node_id = _node_id(node)
    db = get_db()
    with db.cursor() as cur:
        # The newest lease of the node's MAC. A worker cannot choose it, unlike the IP it reports.
        cur.execute("""SELECT w.status, (SELECT l.address FROM lease4 l WHERE l.state = 0 AND l.expire > now()
                              AND l.hwaddr = decode(replace(w.current_mac::text, ':', ''), 'hex')
                              ORDER BY l.expire DESC LIMIT 1)
                       FROM worker_nodes w WHERE w.node_id = %s""", (node_id,))
        row = cur.fetchone() if node_id else None
    if row is None:
        return jsonify(error="unknown node"), 404
    if row[0] != "pre_config":
        return jsonify(error="the reboot listener exists only on pre_config nodes"), 409
    try:
        ip, port = reboot_target(row[1], current_app.config["INTERNAL_CIDR"], current_app.config["REBOOT_PORT"])
    except Invalid as exc:
        return jsonify(error=str(exc)), 409
    try:
        # The connection itself triggers the reboot. Nothing is sent.
        socket.create_connection((ip, port), timeout=5).close()
    except OSError as exc:
        return jsonify(error="could not reach %s:%d: %s" % (ip, port, exc)), 502
    return jsonify(ok=True, ip=ip, port=port)


@bp.post("/<node>/bootstrap")
def make_bootstrap(node):
    """Build the node's bootstrap script and issue the token for its URL (design doc 5.3, 8.9).
    The token goes on the nginx allowlist and works for one fetch."""
    node_id = _node_id(node)
    if node_id is None:
        return jsonify(error="unknown node"), 404
    cfg = current_app.config
    try:
        script = bootstrap.render_script(node_id, bootstrap.settings_from(cfg), cfg["BOOTSTRAP_LIB_DIR"],
                                         "http://%s/inventory/complete" % cfg["INTERNAL_IP"])
    except bootstrap.Unavailable as exc:
        return jsonify(error=str(exc)), 404 if str(exc) == "unknown node" else 409
    token = bootstrap.new_token()
    tokens.issue(get_db(), node_id, token)
    return jsonify(node_id=node_id, token=token, path="/bootstrap/" + token, script=script)


@bp.post("/<node>/deprovision")
def deprovision(node):
    """Queue the removal of a worker (deprovision plan D1). The join service of any admin node drains
    it, powers it off and deletes it. Its disks are left as they are."""
    node_id = _node_id(node)
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM worker_nodes WHERE node_id = %s", (node_id,))
        found = cur.fetchone() if node_id else None
    db.rollback()
    if found is None:
        return jsonify(error="unknown node"), 404
    try:
        with db, db.cursor() as cur:
            cur.execute("INSERT INTO node_ops (kind, target, created_by) "
                        "VALUES ('remove_worker', %s, %s) RETURNING op_id",
                        (node_id, session["user"]))
            op_id = cur.fetchone()[0]
            # The join services listen on this channel and run queued operations in order.
            cur.execute("SELECT pg_notify(%s, '')", (JOIN_CHANNEL,))
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="a removal of this node is already queued or running"), 409
    return jsonify(op_id=op_id, node_id=node_id, state="requested"), 202
