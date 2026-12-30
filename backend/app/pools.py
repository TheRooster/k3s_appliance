"""Node pools (feature roadmap 3, specs/node-pools-plan.md). A pool names its nodes, sets their Kubernetes
labels and OS, suggests mounts for their disks and says which hardware belongs to it. Every route needs a
session.

The functions above the routes hold the rules and touch no database."""
import re

import psycopg2.errors
from flask import Blueprint, jsonify, request, session
from psycopg2.extras import Json

from . import audit, permissions, queue
from .db import get_db
from .permissions import require, requires
from .validate import FS_CHOICES, HOSTNAME, Invalid, check_mountpoint

bp = Blueprint("pools", __name__, url_prefix="/api/pools")

DEFAULT_POOL = "kube"
# An admin node whose image sync wrote image_hosts this recently must hold a version before a pool gets it.
LIVE_SECONDS = 180
MAX_LABELS = 20
MAX_MOUNTS = 16
LABEL_NAME = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
LABEL_PREFIX = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
LABEL_VALUE = re.compile(r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$")
# kubelet refuses these domains, and the appliance sets the appliance/ keys itself.
RESERVED_DOMAINS = ("kubernetes.io", "k8s.io", "k3s.io")
MAC_PREFIX = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){0,5}$")
ARCHES = ("x86_64", "aarch64")
GIB = 2 ** 30


def parse_labels(value):
    """{key: value} of Kubernetes labels an operator may set, or raise Invalid."""
    if not isinstance(value, dict) or len(value) > MAX_LABELS:
        raise Invalid("labels must be an object of at most %d entries" % MAX_LABELS)
    for key, val in value.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise Invalid("a label key and its value must be strings")
        prefix, _, name = key.rpartition("/")
        if (prefix and (len(prefix) > 253 or not LABEL_PREFIX.match(prefix))) or not LABEL_NAME.match(name):
            raise Invalid("%r is not a Kubernetes label key" % key)
        if len(val) > 63 or not LABEL_VALUE.match(val):
            raise Invalid("the value of label %s must be at most 63 characters of letters, digits, - _ ." % key)
        domain = prefix.lower()
        if prefix == "appliance" or any(domain == d or domain.endswith("." + d) for d in RESERVED_DOMAINS):
            raise Invalid("label %s is reserved" % key)
    return dict(value)


def _bound(rules, key, kind, minimum):
    value = rules[key]
    if isinstance(value, bool) or not isinstance(value, kind) or value < minimum:
        raise Invalid("%s must be a number of at least %s" % (key, minimum))


def parse_rules(value):
    """The match rules of a pool. Unknown keys are refused, so a typo cannot make a pool match nothing."""
    if not isinstance(value, dict):
        raise Invalid("rules must be an object")
    out = {}
    for key, val in value.items():
        if key == "arch":
            if val not in ARCHES:
                raise Invalid("arch must be one of: %s" % ", ".join(ARCHES))
        elif key in ("min_cpu_cores", "min_disks"):
            _bound(value, key, int, 1)
        elif key == "min_memory_gib":
            _bound(value, key, (int, float), 0.1)
        elif key == "mac_prefix":
            if not isinstance(val, str) or not MAC_PREFIX.match(val):
                raise Invalid("mac_prefix must be 1 to 6 lowercase hex bytes separated by colons")
        elif key == "discrete_gpu":
            if not isinstance(val, bool):
                raise Invalid("discrete_gpu must be true (needs one) or false (needs none)")
        elif key in ("vendor_contains", "model_contains", "gpu_contains"):
            if not isinstance(val, str) or not 1 <= len(val) <= 64:
                raise Invalid("%s must be 1 to 64 characters" % key)
        else:
            raise Invalid("unknown rule %r" % key)
        out[key] = val
    return out


def parse_mount_template(value):
    """The mounts a pool suggests. Each names the disks it fits by size and solid state."""
    if not isinstance(value, list) or len(value) > MAX_MOUNTS:
        raise Invalid("mounts must be a list of at most %d entries" % MAX_MOUNTS)
    out, seen = [], set()
    for m in value:
        if not isinstance(m, dict) or set(m) - {"mountpoint", "fstype", "min_size_gib", "max_size_gib", "ssd"}:
            raise Invalid("a mount has: mountpoint, fstype, min_size_gib, max_size_gib, ssd")
        check_mountpoint(m.get("mountpoint"))
        if m["mountpoint"] in seen:
            raise Invalid("mountpoint %s appears twice" % m["mountpoint"])
        seen.add(m["mountpoint"])
        entry = {"mountpoint": m["mountpoint"], "fstype": m.get("fstype", "ext4")}
        if entry["fstype"] not in FS_CHOICES:
            raise Invalid("fstype must be one of: %s" % ", ".join(FS_CHOICES))
        for key in ("min_size_gib", "max_size_gib"):
            if key in m:
                _bound(m, key, (int, float), 0.1)
                entry[key] = m[key]
        if "min_size_gib" in entry and "max_size_gib" in entry and entry["min_size_gib"] > entry["max_size_gib"]:
            raise Invalid("min_size_gib is larger than max_size_gib for %s" % m["mountpoint"])
        if "ssd" in m:
            if not isinstance(m["ssd"], bool):
                raise Invalid("ssd must be true or false")
            entry["ssd"] = m["ssd"]
        out.append(entry)
    return out


def parse_pool(body, creating):
    """Validated pool fields. A name is needed to create and cannot change."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    out = {}
    if creating:
        name = body.get("name")
        if not isinstance(name, str) or not HOSTNAME.fullmatch(name):
            raise Invalid("name must be one lowercase DNS label: letters, digits and dashes, 63 characters at most")
        out["name"] = name
    out["labels"] = parse_labels(body.get("labels", {}))
    out["rules"] = parse_rules(body.get("rules", {}))
    out["mounts"] = parse_mount_template(body.get("mounts", []))
    return out


# The id fields of a device and the prefix of each in a mount: what survives a reboot. A filesystem UUID goes first,
# then what names an empty device: the PARTUUID of a partition, the device mapper name of an LVM volume, the UUID of
# a RAID array, the serial or WWN of a disk.
ID_FIELDS = (("uuid", "uuid"), ("partuuid", "partuuid"), ("lv", "lv"), ("md_uuid", "md"), ("serial", "serial"),
             ("wwn", "wwn"))


def disk_id(disk):
    """A name for a device that survives a reboot (see ID_FIELDS). None when discovery found none of them, and then
    no mount can name the device."""
    for field, prefix in ID_FIELDS:
        if isinstance(disk, dict) and isinstance(disk.get(field), str) and disk[field]:
            return "%s:%s" % (prefix, disk[field])
    return None


def is_disk(entry):
    """True for a whole disk. Nodes from before partitions were reported send no kind, and they send disks only."""
    return not isinstance(entry, dict) or entry.get("kind", "disk") == "disk"


# Signatures of a device that belongs to a volume or an encrypted container, even while the volume is not assembled.
MEMBER_TYPES = ("linux_raid_member", "LVM2_member", "crypto_LUKS", "zfs_member", "isw_raid_member", "ddf_raid_member")


def is_free(entry):
    """True when nothing else uses the device: no partition table (the partitions are the devices to use), no holder
    (a PV or RAID member belongs to the volume on top) and no member signature."""
    return not entry.get("ptable") and not entry.get("held") and entry.get("fstype") not in MEMBER_TYPES


def pool_matches(rules, mac, vendor, facts):
    """True when the hardware meets every rule. A pool without rules never matches."""
    if not rules:
        return False
    disks = [d for d in facts.get("disks") or [] if is_disk(d)]
    gpus = facts.get("gpus") or []
    checks = {
        "arch": lambda v: facts.get("arch") == v,
        "min_cpu_cores": lambda v: facts.get("cpu_cores", 0) >= v,
        "min_memory_gib": lambda v: facts.get("memory_bytes", 0) >= v * GIB,
        "min_disks": lambda v: len(disks) >= v,
        "mac_prefix": lambda v: mac.startswith(v),
        "vendor_contains": lambda v: v.lower() in vendor.lower(),
        "model_contains": lambda v: v.lower() in str(facts.get("model", "")).lower(),
        "discrete_gpu": lambda v: any(g.get("discrete") for g in gpus) == v,
        # The make, the model and the ids, so "nvidia", "tesla t4" and "10de" all work.
        "gpu_contains": lambda v: any(v.lower() in " ".join(
            (g.get("make", ""), g.get("model", ""), g.get("vendor_id", ""), g.get("device_id", ""))).lower()
            for g in gpus),
    }
    return all(checks[key](val) for key, val in rules.items())


def matching_pools(pools, mac, vendor, facts):
    """Names of the pools whose rules fit. pools is [(name, rules)]."""
    return [name for name, rules in pools if pool_matches(rules, mac, vendor, facts)]


def disk_fits(entry, disk):
    size = disk.get("size_bytes")
    if not isinstance(size, int):
        return False
    if "min_size_gib" in entry and size < entry["min_size_gib"] * GIB:
        return False
    if "max_size_gib" in entry and size > entry["max_size_gib"] * GIB:
        return False
    if "ssd" in entry:
        rotational = disk.get("rotational")
        if not isinstance(rotational, bool) or (not rotational) != entry["ssd"]:
            return False
    return True


def suggest_mounts(template, disks):
    """One suggestion per template entry: the first unused, identifiable whole disk that fits and that nothing else
    uses. An entry with no disk gets disk None, and the operator picks one, a partition or a volume too. The result
    is a starting point the operator can change."""
    used, out = set(), []
    for entry in template:
        found = None
        for d in disks:
            ident = disk_id(d)
            if ident and ident not in used and is_disk(d) and is_free(d) and disk_fits(entry, d):
                found = ident
                break
        if found:
            used.add(found)
        out.append({"disk": found, "mountpoint": entry["mountpoint"], "fstype": entry["fstype"]})
    return out


# The image of the pool decides the operating system of its nodes.
COLUMNS = ("name, labels, rules, mounts, (SELECT count(*) FROM worker_nodes w WHERE w.pool = p.name), "
           "p.image_id, (SELECT i.name FROM worker_images i WHERE i.image_id = p.image_id) AS image_name, "
           "(SELECT i.version FROM worker_images i WHERE i.image_id = p.image_id) AS image_version, "
           "(SELECT count(*) FROM worker_nodes w WHERE w.pool = p.name AND w.status = 'active' "
           "AND w.boot_image_id IS DISTINCT FROM p.image_id AND w.boot_image_id IS NOT NULL) AS needs_reboot")


def _row(r):
    image = {"id": r[5], "name": r[6], "version": r[7]} if r[5] is not None else None
    # needs_reboot: active members that booted another version than the pool's.
    return {"name": r[0], "labels": r[1], "rules": r[2], "mounts": r[3], "nodes": r[4], "image": image,
            "needs_reboot": r[8]}


@bp.get("")
@requires("Pool", "read")
def list_pools():
    """The pools the user may read. Permissions on Pool have the pool name as scope."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT %s FROM node_pools p ORDER BY name" % COLUMNS)
        rows = [_row(r) for r in cur.fetchall()]
    return jsonify(pools=[r for r in rows if permissions.can("Pool", "read", r["name"])])


@bp.post("")
@requires("Pool", "write")
def create_pool():
    try:
        pool = parse_pool(request.get_json(silent=True), creating=True)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    require("Pool", "write", pool["name"])
    db = get_db()
    try:
        with db, db.cursor() as cur:
            # A new pool boots the image of the default pool until an operator assigns another.
            cur.execute("INSERT INTO node_pools AS p (name, labels, rules, mounts, image_id) "
                        "VALUES (%s, %s, %s, %s, (SELECT image_id FROM node_pools WHERE name = %s)) RETURNING "
                        + COLUMNS, (pool["name"], Json(pool["labels"]), Json(pool["rules"]), Json(pool["mounts"]),
                                    DEFAULT_POOL))
            return jsonify(pool=_row(cur.fetchone())), 201
    except psycopg2.errors.UniqueViolation:
        return jsonify(error="pool %s exists already" % pool["name"]), 409


def _known(name, action):
    """Raise Denied unless the user may act on the pool. A pool the user may not read gets the same answer as an
    unknown one."""
    if not permissions.can("Pool", "read", name):
        raise permissions.Denied("unknown pool")
    require("Pool", action, name)


@bp.put("/<name>")
@requires("Pool", "write")
def edit_pool(name):
    try:
        pool = parse_pool(request.get_json(silent=True), creating=False)
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    _known(name, "write")
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT labels FROM node_pools WHERE name = %s FOR UPDATE", (name,))
        old = cur.fetchone()
        if old is None:
            return jsonify(error="unknown pool"), 404
        cur.execute("UPDATE node_pools p SET labels = %s, rules = %s, mounts = %s WHERE name = %s RETURNING "
                    + COLUMNS, (Json(pool["labels"]), Json(pool["rules"]), Json(pool["mounts"]), name))
        row = _row(cur.fetchone())
        relabeled = 0
        if old[0] != pool["labels"]:
            # A node that joined keeps the labels it booted with until the operation sets the new ones.
            cur.execute("SELECT node_id, label FROM worker_nodes WHERE pool = %s AND status IN ('active', 'lost')",
                        (name,))
            for node_id, label in cur.fetchall():
                if queue.insert_op_once(cur, "relabel_worker", str(node_id), session["user"], label):
                    relabeled += 1
        return jsonify(pool=row, relabel_queued=relabeled)


@bp.delete("/<name>")
@requires("Pool", "delete")
def delete_pool(name):
    _known(name, "delete")
    if name == DEFAULT_POOL:
        return jsonify(error="the default pool cannot be deleted"), 409
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT count(*) FROM worker_nodes WHERE pool = %s", (name,))
        if cur.fetchone()[0]:
            return jsonify(error="the pool still has nodes. Move or deprovision them first."), 409
        cur.execute("SELECT count(*) FROM apps WHERE pool = %s", (name,))
        if cur.fetchone()[0]:
            return jsonify(error="the pool still has apps. Delete them first."), 409
        cur.execute("DELETE FROM node_pools WHERE name = %s RETURNING name", (name,))
        if cur.fetchone() is None:
            return jsonify(error="unknown pool"), 404
    return "", 204


@bp.put("/<name>/image")
@requires("Pool", "write")
def assign_image(name):
    """Sets the worker image of a pool to a ready version. Every pool has one: built-in Alpine is a version like
    the others. Members get it at their next boot, and nothing reboots now."""
    body = request.get_json(silent=True)
    image_id = body.get("image_id") if isinstance(body, dict) else None
    if isinstance(image_id, bool) or not isinstance(image_id, int):
        return jsonify(error="image_id must be the id of a ready image"), 400
    _known(name, "write")
    require("Image", "read")
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT image_id FROM node_pools WHERE name = %s FOR UPDATE", (name,))
        old = cur.fetchone()
        if old is None:
            return jsonify(error="unknown pool"), 404
        detail = {"image_id": image_id, "previous_image_id": old[0]}
        # FOR SHARE holds off a delete of the version until this commits.
        cur.execute("SELECT name, version, state FROM worker_images WHERE image_id = %s FOR SHARE", (image_id,))
        image = cur.fetchone()
        if image is None:
            return jsonify(error="unknown image"), 404
        if image[2] != "ready":
            return jsonify(error="image %s version %d is still uploading" % (image[0], image[1])), 409
        # A worker boots from any admin node, so every node whose image sync ran in the last LIVE_SECONDS needs
        # the files. A node that is down does not hold the assignment back: its sync pulls them when it is back.
        cur.execute("SELECT h.node_id FROM image_hosts h WHERE h.seen_at > now() - make_interval(secs => %s) "
                    "AND NOT EXISTS (SELECT 1 FROM image_copies c WHERE c.image_id = %s AND c.node_id = h.node_id) "
                    "ORDER BY h.node_id", (LIVE_SECONDS, image_id))
        lacking = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT count(*) FROM image_copies WHERE image_id = %s", (image_id,))
        if lacking or cur.fetchone()[0] == 0:
            return jsonify(error="image %s version %d is not on every admin node yet: %s"
                           % (image[0], image[1], ", ".join(lacking) or "no copy is recorded"), lacking=lacking), 409
        cur.execute("UPDATE node_pools SET image_id = %s WHERE name = %s", (image_id, name))
        audit.record(cur, "image_assign", "pool " + name, dict(detail, name=image[0], version=image[1]))
        return jsonify(pool=name, image_id=image_id)
