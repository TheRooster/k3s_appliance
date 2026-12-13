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
import re
import socket
import uuid

import psycopg2.errors
from flask import Blueprint, current_app, jsonify, request, session
from psycopg2.extras import Json

from . import inventory, leases, queue
from .db import get_db
from .validate import DISK, HOSTNAME, Invalid

bp = Blueprint("nodes", __name__, url_prefix="/api/nodes")

OS_CHOICES = ("alpine",)           # design doc 1: v1 targets Alpine only
DEFAULT_POOL = "kube"
FS_CHOICES = ("ext4", "xfs")
# No spaces or newlines: the value becomes a field of /etc/fstab.
MOUNTPOINT = re.compile(r"/[A-Za-z0-9._/-]*")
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
    out["hostname"] = hostname_of(out["node_id"], out["label"], out["pre_config"])
    for k in ("last_seen_at", "created_at", "updated_at", "k8s_ready_changed_at"):
        out[k] = out[k].isoformat() if out[k] else None
    return out


def hostname_of(node_id, label, pre_config):
    """The name k3s and the UI use. A node configured before hostnames existed keeps node-<id>. A node
    that is still unconfigured has no name yet."""
    if label:
        return label
    return "node-" + node_id[:8] if pre_config else None


def _node_id(value):
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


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
        if not isinstance(disk, str) or not DISK.fullmatch(disk) or disk not in disks:
            raise Invalid("disk %r was not reported by the node" % (disk,))
        if (not isinstance(point, str) or not MOUNTPOINT.fullmatch(point) or point.startswith("//")
                or posixpath.normpath(point) != point):
            raise Invalid("mountpoint must be a normalized absolute path of letters, digits and . _ - /")
        if fs not in FS_CHOICES:
            raise Invalid("fstype must be one of: %s" % ", ".join(FS_CHOICES))
        if disk in seen_disks or point in seen_points:
            raise Invalid("each disk and each mountpoint may appear once")
        seen_disks.add(disk), seen_points.add(point)
        clean.append({"disk": disk, "mountpoint": point, "fstype": fs})
    return {"os": os_name, "mounts": clean}


def _disk_names(hw):
    return {d["name"] for d in (hw or {}).get("disks", []) if isinstance(d, dict) and isinstance(d.get("name"), str)}


@bp.get("")
def list_nodes():
    status = request.args.get("status")
    db = get_db()
    with db, db.cursor() as cur:
        if status:
            cur.execute("SELECT %s FROM worker_nodes WHERE status = %%s ORDER BY created_at" % COLUMNS, (status,))
        else:
            cur.execute("SELECT %s FROM worker_nodes ORDER BY created_at" % COLUMNS)
        nodes = [_row(r) for r in cur.fetchall()]
        # Worker removals of the last day, so a finished or failed one stays visible for a while.
        cur.execute("SELECT op_id, target, state, progress, message, created_at, target_name FROM node_ops "
                    "WHERE kind = 'remove_worker' AND created_at > now() - interval '1 day' ORDER BY op_id DESC")
        ops = [dict(zip(("op_id", "node_id", "state", "progress", "message"), r[:5]), created_at=r[5].isoformat(),
                    name=r[6] or r[1]) for r in cur.fetchall()]
        cur.execute("SELECT count(*) FILTER (WHERE status = 'pre_config' AND pre_config IS NULL), "
                    "count(*) FILTER (WHERE created_at > now() - interval '1 hour') FROM worker_nodes")
        pending, last_hour = cur.fetchone()
    discovery = {"pending": pending, "max_pending": inventory.MAX_PENDING, "new_last_hour": last_hour}
    return jsonify(nodes=nodes, ops=ops, discovery=discovery)


def name_is_taken(cur, name):
    """A hostname is unique among the workers and the admin nodes."""
    cur.execute("SELECT EXISTS (SELECT 1 FROM worker_nodes WHERE label = %s) "
                "OR EXISTS (SELECT 1 FROM admin_nodes WHERE hostname = %s OR node_id = %s)", (name, name, name))
    return cur.fetchone()[0]


def next_pool_name(cur, pool=DEFAULT_POOL):
    """The next free <pool>-<number>. The counter only grows, so a number is not used twice. A name that
    an operator typed is skipped."""
    while True:
        cur.execute("UPDATE node_pools SET next_number = next_number + 1 WHERE name = %s RETURNING next_number - 1",
                    (pool,))
        name = "%s-%d" % (pool, cur.fetchone()[0])
        if not name_is_taken(cur, name):
            return name


def parse_hostname(body):
    """The hostname an operator typed, or None when the field is empty or missing."""
    typed = body.get("hostname") if isinstance(body, dict) else None
    if typed is None or typed == "":
        return None
    if not isinstance(typed, str) or not HOSTNAME.fullmatch(typed):
        raise Invalid("hostname must be one lowercase DNS label: letters, digits and dashes, 63 characters at most")
    return typed


@bp.put("/<node>/pre-config")
def set_pre_config(node):
    node_id = _node_id(node)
    body = request.get_json(silent=True)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT hw_facts, label, status FROM worker_nodes WHERE node_id = %s FOR UPDATE", (node_id,))
        row = cur.fetchone() if node_id else None
        if row is None:
            return jsonify(error="unknown node"), 404
        hw, label, status = row
        try:
            pre = parse_pre_config(body, _disk_names(hw))
            typed = parse_hostname(body)
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
        if status == "pre_config":
            if typed and typed != label and name_is_taken(cur, typed):
                return jsonify(error="the hostname %s is in use" % typed), 409
            label = typed or label or next_pool_name(cur)
        elif typed and typed != label:
            # k3s keeps the name of a node that joined. A new name needs the node removed and booted again.
            return jsonify(error="a node that has joined keeps its hostname. Deprovision it to rename it."), 409
        # status stays as it is: only the reboot and boot flow move a node on.
        cur.execute("UPDATE worker_nodes SET pre_config = %s, label = %s, updated_at = now() "
                    "WHERE node_id = %s RETURNING " + COLUMNS, (Json(pre), label, node_id))
        return jsonify(node=_row(cur.fetchone()))


def reboot_target(address, cidr, port):
    """Return (ip, port) to connect to, or raise Invalid."""
    try:
        ip = ipaddress.ip_address(address)
        net = ipaddress.ip_network(cidr)
    except (ValueError, TypeError):
        raise Invalid("node has no current DHCP lease")
    # The addresses below the pool belong to the admin nodes and the VIP.
    if ip not in net or int(ip) < int(net.network_address) + leases.POOL_FIRST:
        raise Invalid("leased IP %s is outside the worker address pool" % ip)
    return str(ip), port


@bp.post("/<node>/reboot")
def reboot(node):
    node_id = _node_id(node)
    db = get_db()
    with db, db.cursor() as cur:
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


@bp.post("/<node>/deprovision")
def deprovision(node):
    """Queue the removal of a worker (deprovision plan D1). The join service of any admin node drains
    it, powers it off and deletes it. Its disks are left as they are."""
    node_id = _node_id(node)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT label, pre_config, current_mac::text FROM worker_nodes WHERE node_id = %s", (node_id,))
        found = cur.fetchone() if node_id else None
    if found is None:
        return jsonify(error="unknown node"), 404
    name = hostname_of(node_id, found[0], found[1]) or found[2]
    try:
        with db, db.cursor() as cur:
            op_id = queue.insert_op(cur, "remove_worker", node_id, session["user"], target_name=name)
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="a removal of this node is already queued or running"), 409
    return jsonify(op_id=op_id, node_id=node_id, state="requested"), 202
