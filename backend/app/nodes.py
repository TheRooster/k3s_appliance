"""Pre-config API for the admin UI (design doc 5.1 steps 4 and 6). Permissions on Node have the node's pool as
scope. A node without a pool yet is visible to everyone with Node read, and setting it up needs Node write in the
pool it gets.

The reboot action opens a TCP connection to the node's netcat listener, which runs
`nc -l -e /sbin/reboot`. Workers report their own IP, so the target is limited to the
DHCP pool of the internal network and to the one configured listener port.
"""
import csv
import functools
import ipaddress
import os
import re
import socket
import uuid

import psycopg2.errors
from flask import Blueprint, current_app, jsonify, request, session
from psycopg2.extras import Json

from appliance_common import reservations

from . import inventory, leases, permissions, pools, queue
from .db import get_db
from .permissions import require, requires
from .validate import FS_CHOICES, HOSTNAME, Invalid, check_mountpoint

bp = Blueprint("nodes", __name__, url_prefix="/api/nodes")

DEFAULT_POOL = pools.DEFAULT_POOL
COLUMNS = ("node_id, current_mac, label, status, hw_facts, pre_config, last_seen_at, created_at, updated_at, "
           "k8s_ready, k8s_ready_changed_at, pool, boot_image_id, "
           "(SELECT p.image_id FROM node_pools p WHERE p.name = worker_nodes.pool) AS pool_image_id, "
           "(SELECT i.name || ' version ' || i.version FROM worker_images i "
           "WHERE i.image_id = worker_nodes.boot_image_id) AS boot_image, "
           "(SELECT i.name || ' version ' || i.version FROM node_pools p "
           "JOIN worker_images i ON i.image_id = p.image_id WHERE p.name = worker_nodes.pool) AS pool_image")
# The subqueries hold no comma, so a split on ", " gives one entry per column. An entry's key is its alias.
KEYS = [c.split(" AS ")[-1].strip() for c in COLUMNS.split(", ")]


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
    out = dict(zip(KEYS, r))
    # An active node runs the version it booted. Its pool may have another one since (worker images plan, step 8).
    out["needs_reboot"] = (out["status"] == "active" and out["boot_image_id"] is not None
                           and out["boot_image_id"] != out["pool_image_id"])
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
    return "node-" + node_id[:8] if pre_config is not None else None


def _node_id(value):
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def parse_pre_config(body, disks, used=frozenset()):
    """Validate the operator's pre-config. disks is the set of device identifiers the node reported (pools.disk_id),
    which survive a reboot. used is the subset that another device uses, and a mount may not name one."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    mounts = body.get("mounts", [])
    if not isinstance(mounts, list) or len(mounts) > 64:
        raise Invalid("mounts must be a list of at most 64 entries")
    clean, seen_disks, seen_points = [], set(), set()
    for m in mounts:
        if not isinstance(m, dict):
            raise Invalid("each mount must be an object")
        disk, point, fs = m.get("disk"), m.get("mountpoint"), m.get("fstype", "ext4")
        if not isinstance(disk, str) or disk not in disks:
            raise Invalid("disk %r was not reported by the node. A device is named by uuid:, partuuid:, lv:, md:, "
                          "serial: or wwn:" % (disk,))
        if disk in used:
            raise Invalid("%s has partitions or is part of another device. Mount one of those instead" % disk)
        check_mountpoint(point)
        if fs not in FS_CHOICES:
            raise Invalid("fstype must be one of: %s" % ", ".join(FS_CHOICES))
        if disk in seen_disks or point in seen_points:
            raise Invalid("each disk and each mountpoint may appear once")
        seen_disks.add(disk), seen_points.add(point)
        clean.append({"disk": disk, "mountpoint": point, "fstype": fs})
    return {"mounts": clean}


def _disk_ids(hw):
    return {i for i in (pools.disk_id(d) for d in (hw or {}).get("disks", [])) if i}


def _used_ids(hw):
    """The ids of the devices that something else uses (a disk with partitions, a PV, a RAID member). A mount of one
    would format a device under the volumes on top of it."""
    return {i for i in (pools.disk_id(d) for d in (hw or {}).get("disks", []) if not pools.is_free(d)) if i}


def visible(pool):
    return pool is None or permissions.can("Node", "read", pool)


@bp.get("")
@requires("Node", "read")
def list_nodes():
    status = request.args.get("status")
    db = get_db()
    with db, db.cursor() as cur:
        if status:
            cur.execute("SELECT %s FROM worker_nodes WHERE status = %%s ORDER BY created_at" % COLUMNS, (status,))
        else:
            cur.execute("SELECT %s FROM worker_nodes ORDER BY created_at" % COLUMNS)
        rows = [_row(r) for r in cur.fetchall()]
        nodes = [n for n in rows if visible(n["pool"])]
        hidden = {n["node_id"] for n in rows} - {n["node_id"] for n in nodes}
        cur.execute("SELECT name, rules FROM node_pools ORDER BY name")
        rules = cur.fetchall()
        for n in nodes:
            # More than one name: the operator chooses. None: the default pool.
            n["pool_matches"] = pools.matching_pools(rules, n["current_mac"], n["vendor"], n["hw_facts"] or {})
        # Worker removals, relabels and reboots of the last day, so a finished or failed one stays visible for a while.
        cur.execute("SELECT op_id, target, state, progress, message, created_at, target_name, kind FROM node_ops "
                    "WHERE kind IN ('remove_worker', 'relabel_worker', 'reboot_worker') "
                    "AND created_at > now() - interval '1 day' "
                    "ORDER BY op_id DESC")
        ops = [dict(zip(("op_id", "node_id", "state", "progress", "message"), r[:5]), created_at=r[5].isoformat(),
                    name=r[6] or r[1], kind=r[7]) for r in cur.fetchall() if r[1] not in hidden]
        cur.execute("SELECT count(*) FILTER (WHERE status = 'pre_config' AND pre_config IS NULL), "
                    "count(*) FILTER (WHERE created_at > now() - interval '1 hour') FROM worker_nodes")
        pending, last_hour = cur.fetchone()
    discovery = {"pending": pending, "max_pending": inventory.MAX_PENDING, "new_last_hour": last_hour}
    return jsonify(nodes=nodes, ops=ops, discovery=discovery)


@bp.get("/<node>")
@requires("Node", "read")
def get_node(node):
    """One worker for its detail page: the list row, its pool, and its last 20 operations."""
    node_id = _node_id(node)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s FROM worker_nodes WHERE node_id = %%s" % COLUMNS, (node_id,))
        row = cur.fetchone() if node_id else None
        out = _row(row) if row else None
        if out is None or not visible(out["pool"]):
            return jsonify(error="unknown node"), 404
        cur.execute("SELECT name, rules FROM node_pools ORDER BY name")
        out["pool_matches"] = pools.matching_pools(cur.fetchall(), out["current_mac"], out["vendor"],
                                                   out["hw_facts"] or {})
        cur.execute("SELECT labels FROM node_pools WHERE name = %s", (out["pool"],))
        labels = cur.fetchone()
        cur.execute("SELECT op_id, kind, state, progress, message, created_by, created_at FROM node_ops "
                    "WHERE target = %s ORDER BY op_id DESC LIMIT 20", (out["node_id"],))
        ops = [dict(zip(("op_id", "kind", "state", "progress", "message", "created_by"), r[:6]),
                    created_at=r[6].isoformat()) for r in cur.fetchall()]
    return jsonify(node=out, pool_labels=labels[0] if labels else {}, ops=ops)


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


def auto_named(label, pool):
    """True for a name a pool gave, <pool>-<number>. An operator can type the same form, which is fine."""
    return bool(label) and re.fullmatch(re.escape(pool) + r"-\d+", label) is not None


def parse_pool_name(body):
    pool = body.get("pool") if isinstance(body, dict) else None
    if pool is None:
        return None
    if not isinstance(pool, str) or not HOSTNAME.fullmatch(pool):
        raise Invalid("pool must be the name of a node pool")
    return pool


@bp.put("/<node>/pre-config")
@requires("Node", "write")
def set_pre_config(node):
    node_id = _node_id(node)
    body = request.get_json(silent=True)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT hw_facts, label, status, pool, current_mac::text FROM worker_nodes "
                    "WHERE node_id = %s FOR UPDATE", (node_id,))
        row = cur.fetchone() if node_id else None
        if row is None or not visible(row[3]):
            return jsonify(error="unknown node"), 404
        hw, label, status, old_pool, mac = row
        try:
            pre = parse_pre_config(body, _disk_ids(hw), _used_ids(hw))
            typed = parse_hostname(body)
            pool = parse_pool_name(body) or old_pool
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
        if old_pool:
            require("Node", "write", old_pool)
        require("Node", "write", pool)
        cur.execute("SELECT 1 FROM node_pools WHERE name = %s", (pool,))
        if cur.fetchone() is None:
            return jsonify(error="unknown pool %s" % pool), 400
        if status == "pre_config":
            if typed and typed != label and name_is_taken(cur, typed):
                return jsonify(error="the hostname %s is in use" % typed), 409
            if typed:
                label = typed
            elif not label or (pool != old_pool and auto_named(label, old_pool)):
                label = next_pool_name(cur, pool)
        elif typed and typed != label:
            # k3s keeps the name of a node that joined. A new name needs the node removed and booted again.
            return jsonify(error="a node that has joined keeps its hostname. Deprovision it to rename it."), 409
        # status stays as it is: only the reboot and boot flow move a node on.
        cur.execute("UPDATE worker_nodes SET pre_config = %s, label = %s, pool = %s, updated_at = now() "
                    "WHERE node_id = %s RETURNING " + COLUMNS, (Json(pre), label, pool, node_id))
        out = _row(cur.fetchone())
        # From now on the worker gets the address it leased in discovery on every boot.
        if mac:
            reservations.reserve(cur, mac)
        if status != "pre_config" and pool != old_pool:
            # A node that joined gets the labels of its new pool from the join service.
            queue.insert_op_once(cur, "relabel_worker", node_id, session["user"], hostname_of(node_id, label, pre))
        return jsonify(node=out)


@bp.get("/<node>/suggest-mounts")
@requires("Node", "read")
def suggest_mounts(node):
    """The mounts the pool's template suggests for this node's disks. Entries that no disk fits come back
    with disk null. The operator can change every entry."""
    node_id = _node_id(node)
    pool = request.args.get("pool", "")
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT hw_facts FROM worker_nodes WHERE node_id = %s", (node_id,))
        row = cur.fetchone() if node_id else None
        cur.execute("SELECT mounts FROM node_pools WHERE name = %s", (pool,))
        found = cur.fetchone()
    if row is None:
        return jsonify(error="unknown node"), 404
    if found is None:
        return jsonify(error="unknown pool"), 404
    return jsonify(mounts=pools.suggest_mounts(found[0], (row[0] or {}).get("disks") or []))


@bp.post("/assign")
@requires("Node", "write")
def assign_pool():
    """Give several waiting nodes a pool in one request: its suggested mounts and the next pool
    hostname. A node with no disk for a template mount, or already configured, is skipped with a reason.
    The operator reboots the nodes afterwards."""
    body = request.get_json(silent=True)
    ids = body.get("node_ids") if isinstance(body, dict) else None
    pool = body.get("pool") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not 1 <= len(ids) <= 64 or not all(isinstance(i, str) for i in ids):
        return jsonify(error="node_ids must be a list of 1 to 64 node ids"), 400
    db = get_db()
    results = []
    with db, db.cursor() as cur:
        found = None
        if isinstance(pool, str):
            cur.execute("SELECT mounts FROM node_pools WHERE name = %s", (pool,))
            found = cur.fetchone()
        if found is None:
            return jsonify(error="unknown pool"), 400
        require("Node", "write", pool)
        for raw in ids:
            node_id = _node_id(raw)
            cur.execute("SELECT hw_facts, status, pre_config, pool FROM worker_nodes WHERE node_id = %s FOR UPDATE",
                        (node_id,))
            row = cur.fetchone() if node_id else None
            if row is None or not visible(row[3]):
                results.append({"node_id": raw, "assigned": False, "reason": "unknown node"})
                continue
            hw, status, existing, _ = row
            if status != "pre_config" or existing is not None:
                results.append({"node_id": node_id, "assigned": False, "reason": "the node is configured already"})
                continue
            mounts = pools.suggest_mounts(found[0], (hw or {}).get("disks") or [])
            missing = [m["mountpoint"] for m in mounts if m["disk"] is None]
            if missing:
                results.append({"node_id": node_id, "assigned": False,
                                "reason": "no disk fits the mount %s" % ", ".join(missing)})
                continue
            name = next_pool_name(cur, pool)
            cur.execute("UPDATE worker_nodes SET pre_config = %s, label = %s, pool = %s, updated_at = now() "
                        "WHERE node_id = %s", (Json({"mounts": mounts}), name, pool, node_id))
            results.append({"node_id": node_id, "assigned": True, "hostname": name})
    return jsonify(results=results)


def reboot_target(address, cidr, port):
    """Return (ip, port) to connect to, or raise Invalid."""
    try:
        ip = ipaddress.ip_address(address)
        net = ipaddress.ip_network(cidr)
    except (ValueError, TypeError):
        raise Invalid("node has no current DHCP lease") from None
    # The addresses below the pool belong to the admin nodes and the VIP.
    if ip not in net or int(ip) < int(net.network_address) + leases.POOL_FIRST:
        raise Invalid("leased IP %s is outside the worker address pool" % ip)
    return str(ip), port


@bp.post("/<node>/reboot")
@requires("Node", "write")
def reboot(node):
    """A node in discovery reboots through its listener. A joined node is drained and rebooted by a job on
    it (generic worker ops plan, R5), which the join service of any admin node runs."""
    node_id = _node_id(node)
    db = get_db()
    with db, db.cursor() as cur:
        # The newest lease of the node's MAC. A worker cannot choose it, unlike the IP it reports.
        cur.execute("""SELECT w.status, (SELECT l.address FROM lease4 l WHERE l.state = 0 AND l.expire > now()
                              AND l.hwaddr = decode(replace(w.current_mac::text, ':', ''), 'hex')
                              ORDER BY l.expire DESC LIMIT 1), w.label, w.pre_config, w.pool
                       FROM worker_nodes w WHERE w.node_id = %s""", (node_id,))
        row = cur.fetchone() if node_id else None
    if row is not None and not visible(row[4]):
        row = None
    if row is not None:
        require("Node", "write", row[4])
    if row is not None and row[0] == "active":
        try:
            with db, db.cursor() as cur:
                op_id = queue.insert_op(cur, "reboot_worker", node_id, session["user"],
                                        target_name=hostname_of(node_id, row[2], row[3]))
        except psycopg2.errors.UniqueViolation:
            return jsonify(error="an operation on this node is already queued or running"), 409
        return jsonify(op_id=op_id, node_id=node_id, state="requested"), 202
    if row is None:
        return jsonify(error="unknown node"), 404
    if row[0] != "pre_config":
        return jsonify(error="a %s node cannot be rebooted. A lost node needs a power cycle" % row[0]), 409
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
@requires("Node", "delete")
def deprovision(node):
    """Queue the removal of a worker (deprovision plan D1). The join service of any admin node drains
    it, powers it off and deletes it. Its disks are left as they are."""
    node_id = _node_id(node)
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT label, pre_config, current_mac::text, pool FROM worker_nodes WHERE node_id = %s",
                    (node_id,))
        found = cur.fetchone() if node_id else None
    if found is None or not visible(found[3]):
        return jsonify(error="unknown node"), 404
    require("Node", "delete", found[3])
    name = hostname_of(node_id, found[0], found[1]) or found[2]
    try:
        with db, db.cursor() as cur:
            op_id = queue.insert_op(cur, "remove_worker", node_id, session["user"], target_name=name)
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="a removal of this node is already queued or running"), 409
    return jsonify(op_id=op_id, node_id=node_id, state="requested"), 202
