"""Copies node readiness from k3s into worker_nodes.k8s_ready. One process: python3 -m reconciler.node_sync

Every NODE_SYNC_INTERVAL seconds (default 30) it lists the k3s nodes that carry the label
appliance/node-id and writes each node's Ready condition. A worker that k3s does not list gets NULL.
A node with Ready status False or Unknown is written as FALSE. When the k3s API cannot be reached it changes nothing,
so an API outage never marks workers down.
Each pass also sets the pool label node-restriction.kubernetes.io/appliance-pool, which no kubelet may set, on the
k3s node whose name and appliance/node-id match a worker row (worker_nodes.k8s_name, written at its boot). It removes
the label from every other node, so a node joined with a stolen token under a name of its own gets no pool.
Each pass also deletes stale discovered nodes: no pre-config, unseen for 24 hours, and no current
Kea lease for the MAC. A real node waiting in discovery heartbeats, so only abandoned rows go.
An active worker that is not Ready for LOST_AFTER seconds (default 300) gets status 'lost', and a lost
worker that is Ready again gets 'active' (design doc 5.2). This step also waits while the API is down.
Each pass also writes whether the services of this admin node run (admin_services), for the dashboard, the
result of the last backup of this node as service 'backup' (BACKUP_STATUS_FILE, from k8s-appliance-backup), how full
its disks are as service 'disk', the appliance build it runs as service 'build', and the
hardware of this admin node (admin_nodes.hw_facts), in the format of a worker's discovery post
(templates/worker/discover.sh).
Needs NODE_SYNC_DSN, NODE_SYNC_TOKEN_FILE and NODE_SYNC_CA_FILE. Optional K3S_API (default
https://127.0.0.1:6443). Reads the node id from NODE_ID_FILE.
"""
import json
import logging
import os
import re
import ssl
import subprocess
import time
import urllib.parse
import urllib.request

import psycopg2

from appliance_common import node_id as own_node_id
from appliance_common import reservations
from appliance_common.db import connect
from appliance_common.lb import POOL_LABEL

log = logging.getLogger("node_sync")
LABEL = "appliance/node-id"

# service -> its possible systemd units. The Kea unit has another name on each distribution. The firewall is not here:
# its unit only loads the rules at boot, and the iptables reconciler checks the live rules.
SERVICES = {
    "haproxy": ("haproxy",), "keepalived": ("keepalived",), "nginx": ("nginx",), "patroni": ("patroni",),
    "etcd": ("etcd",), "k3s": ("k3s",), "kea": ("kea-dhcp4-server", "isc-kea-dhcp4-server", "kea-dhcp4"),
    "haproxy-reconciler": ("haproxy-reconciler",), "keepalived-reconciler": ("keepalived-reconciler",),
    "nginx-reconciler": ("nginx-reconciler",), "iptables-reconciler": ("iptables-reconciler",),
}


BACKUP_STATUS_FILE = os.environ.get("BACKUP_STATUS_FILE", "/var/lib/k8s-appliance/backup-status.json")


def backup_state(path=None):
    """(state, detail) of the last backup: ok or failed with the status file as detail, none before the first one, and
    unknown with the error when the file cannot be read."""
    try:
        with open(path or BACKUP_STATUS_FILE) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return "none", {}
    except (OSError, ValueError) as exc:
        return "unknown", {"error": str(exc)[:300]}
    if not isinstance(doc, dict) or doc.get("state") not in ("ok", "failed"):
        return "unknown", {"error": "no state in the status file"}
    return doc["state"], doc


BUILD_FILE = os.environ.get("BUILD_FILE", "/etc/k8s-appliance/build")


def build_state(path=None):
    """(state, detail) of the appliance build this node runs: ok with the hash of the repository it was installed
    from, which the last task of site.yml writes. none before the first run that writes it."""
    path = path or BUILD_FILE
    try:
        text = read(path)
    except FileNotFoundError:
        return "none", {}
    except OSError as exc:
        return "unknown", {"error": str(exc)[:300]}
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        return "unknown", {"error": "no build hash in " + path}
    return "ok", {"build": text}


# Used space of a filesystem, in percent, at which the disk report is low and full. The backup script keeps 10% free.
DISK_LOW, DISK_FULL = 80, 90
# Filesystems of images and optical media: always full, and they do not grow.
IMAGE_FS = ("iso9660", "udf", "squashfs", "erofs")


def disk_state(mounts="/proc/mounts"):
    """(state, detail) of the local filesystems: ok, low when one is DISK_LOW% used or more, full at DISK_FULL%, and
    unknown when none can be read. Counts each filesystem on a /dev device once, under the first path that mounts it,
    so bind mounts and the mounts of k3s pods do not repeat it. Loop devices and IMAGE_FS hold images. The read-only
    flag does not count: ProtectSystem=strict of this service shows every filesystem read-only."""
    seen, rows = set(), []
    with open(mounts) as f:
        for line in f:
            dev, path, fstype = line.split()[:3]
            if not dev.startswith("/dev/") or dev.startswith("/dev/loop") or fstype in IMAGE_FS or dev in seen:
                continue
            path = path.replace("\\040", " ")
            try:
                st = os.statvfs(path)
            except OSError:
                continue
            seen.add(dev)
            if not st.f_blocks:
                continue
            size, avail = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
            rows.append({"path": path, "size": size, "avail": avail, "used_pct": round(100 * (size - avail) / size, 1)})
    if not rows:
        return "unknown", {"error": "no local filesystem in " + mounts}
    worst = max(r["used_pct"] for r in rows)
    return ("full" if worst >= DISK_FULL else "low" if worst >= DISK_LOW else "ok"), {"mounts": rows}


def read(path):
    with open(path) as f:
        return f.read().strip()


def k3s_api(path, patch=None):
    """GET path of the k3s API, or a merge PATCH of it with patch. Returns the JSON answer."""
    api = os.environ.get("K3S_API", "https://127.0.0.1:6443")
    headers = {"Authorization": "Bearer " + read(os.environ["NODE_SYNC_TOKEN_FILE"])}
    if patch is not None:
        headers["Content-Type"] = "application/merge-patch+json"
    req = urllib.request.Request(api + path, headers=headers, method="GET" if patch is None else "PATCH",
                                 data=None if patch is None else json.dumps(patch).encode())
    ctx = ssl.create_default_context(cafile=os.environ["NODE_SYNC_CA_FILE"])
    with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
        return json.load(resp)


def k3s_nodes(items):
    """Return {node_id: ready} for each k3s node in items with the appliance label."""
    found = {}
    for item in items:
        node_id = (item["metadata"].get("labels") or {}).get(LABEL)
        if not node_id:
            continue
        status = next((c["status"] for c in item["status"].get("conditions", []) if c["type"] == "Ready"), None)
        # A node that stopped reporting has status "Unknown". k3s still lists it, so it is not ready.
        # A node object with no Ready condition yet is new, and counts as not ready too.
        found[node_id] = status == "True"
    return found


def pool_changes(booted, items):
    """[(node name, pool or None)] for each k3s node in items whose pool label is wrong. booted maps a worker's node
    id to (k8s_name, pool). Only the node with the name the worker booted with gets the pool."""
    out = []
    for item in items:
        name, labels = item["metadata"]["name"], item["metadata"].get("labels") or {}
        row = booted.get(labels.get(LABEL))
        want = row[1] if row and row[0] == name else None
        if labels.get(POOL_LABEL) != want:
            out.append((name, want))
    return out


def set_pools(conn, items):
    """Correct the pool label of the k3s nodes in items. Returns the changes made."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT node_id::text, k8s_name, pool FROM worker_nodes WHERE k8s_name IS NOT NULL")
        booted = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    done = []
    for name, pool in pool_changes(booted, items):
        try:
            k3s_api("/api/v1/nodes/" + urllib.parse.quote(name, safe=""), {"metadata": {"labels": {POOL_LABEL: pool}}})
        except (OSError, ValueError) as exc:
            log.warning("pool label of %s not set: %s", name, exc)
            continue
        done.append((name, pool))
    return done


def sync(conn, found):
    """Write found into worker_nodes. Returns the number of rows that changed."""
    changed = 0
    with conn, conn.cursor() as cur:
        for node_id, ready in found.items():
            cur.execute(
                """UPDATE worker_nodes SET k8s_ready = %s, k8s_ready_changed_at = now()
                   WHERE node_id = %s AND k8s_ready IS DISTINCT FROM %s""", (ready, node_id, ready))
            changed += cur.rowcount
        # Rows that have a value but are not in k3s any more (the node object is gone).
        cur.execute(
            """UPDATE worker_nodes SET k8s_ready = NULL, k8s_ready_changed_at = now()
               WHERE k8s_ready IS NOT NULL AND NOT (node_id::text = ANY(%s))""", (list(found),))
        changed += cur.rowcount
    return changed


def mark_lost(conn, after):
    """Move active workers not Ready for `after` seconds to lost, and Ready lost workers back.
    Returns (lost, back) lists of node ids."""
    with conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE worker_nodes SET status = 'lost', updated_at = now()
               WHERE status = 'active' AND k8s_ready IS NOT TRUE
                 AND COALESCE(k8s_ready_changed_at, updated_at) < now() - make_interval(secs => %s)
               RETURNING node_id::text""", (after,))
        lost = [r[0] for r in cur.fetchall()]
        cur.execute("""UPDATE worker_nodes SET status = 'active', updated_at = now()
                       WHERE status = 'lost' AND k8s_ready RETURNING node_id::text""")
        return lost, [r[0] for r in cur.fetchall()]


# Kept in step with the delete below.
STALE = """status = 'pre_config' AND pre_config IS NULL AND last_seen_at < now() - interval '24 hours'
           AND NOT EXISTS (SELECT 1 FROM lease4 l WHERE l.state = 0 AND l.expire > now()
                           AND l.hwaddr = decode(replace(current_mac::text, ':', ''), 'hex'))"""


def prune(conn):
    """Delete stale discovered nodes. Returns their MACs."""
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM worker_node_mac_history WHERE node_id IN (SELECT node_id FROM worker_nodes WHERE %s)"
                    % STALE)
        cur.execute("DELETE FROM worker_nodes WHERE %s RETURNING current_mac::text" % STALE)
        return [r[0] for r in cur.fetchall()]


def service_states():
    """{service: state} with the words of systemctl is-active: active, activating, inactive, failed. A unit that does
    not exist is inactive. Raises ValueError when systemd does not answer for every unit."""
    units = [u for names in SERVICES.values() for u in names]
    # The exit code is not 0 when any unit is down, so only the output counts.
    done = subprocess.run(["systemctl", "is-active", *units], capture_output=True, text=True, timeout=10)
    lines = done.stdout.split()
    if len(lines) != len(units):
        raise ValueError("systemctl is-active: %s" % (done.stderr.strip() or done.stdout.strip()))
    by_unit = dict(zip(units, lines))
    return {service: next((by_unit[u] for u in names if by_unit[u] != "inactive"), "inactive")
            for service, names in SERVICES.items()}


def report_services(conn, node, states, valid_for, details=None):
    details = details or {}
    with conn, conn.cursor() as cur:
        for service, state in states.items():
            cur.execute(
                """INSERT INTO admin_services (node_id, service, state, checked_at, valid_until, detail)
                   VALUES (%s, %s, %s, now(), now() + make_interval(secs => %s), %s)
                   ON CONFLICT (node_id, service) DO UPDATE SET state = EXCLUDED.state,
                     checked_at = EXCLUDED.checked_at, valid_until = EXCLUDED.valid_until, detail = EXCLUDED.detail""",
                (node, service, state, valid_for, json.dumps(details.get(service, {}))))


# Devices that hold no data of their own, as in discover.sh.
SKIP_DEVICES = ("loop", "ram", "zram", "nbd", "sr", "fd")
TOKEN = re.compile(r"[^A-Za-z0-9._-]")


def _text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _token(*paths):
    """The first readable file as one safe token, as token() in discover.sh."""
    for path in paths:
        value = TOKEN.sub("_", _text(path)).strip("_")
        if value:
            return value
    return None


def _lsblk():
    """{kernel name: lsblk fields}. lsblk reads the udev database, so this user needs no access to the devices."""
    done = subprocess.run(["lsblk", "-J", "-o", "KNAME,UUID,FSTYPE,PARTUUID,PTTYPE,MOUNTPOINT"],
                          capture_output=True, text=True, timeout=10, check=True)
    found = {}

    def walk(items):
        for d in items:
            found[d["kname"]] = d
            walk(d.get("children") or [])
    walk(json.loads(done.stdout)["blockdevices"])
    return found


def _entry(kind, name, sysdir, blk, extra):
    """One entry of the disk list, with the fields of entry() in discover.sh and the mountpoint."""
    e = {"name": name, "kind": kind, "size_bytes": int(_text(os.path.join(sysdir, "size")) or 0) * 512}
    b = blk.get(name, {})
    for field, key in (("uuid", "uuid"), ("fstype", "fstype"), ("partuuid", "partuuid")):
        value = TOKEN.sub("_", b.get(key) or "")
        if value:
            e[field] = value
    if b.get("pttype"):
        e["ptable"] = True
    holders = os.path.join(sysdir, "holders")
    if os.path.isdir(holders) and os.listdir(holders):
        e["held"] = True
    if b.get("mountpoint"):
        e["mountpoint"] = b["mountpoint"]
    e.update(extra)
    return e


def disks(root="/", blk=None):
    """The disks, partitions, LVM volumes and RAID arrays under root/sys/block, as collect_disks() in discover.sh."""
    blk = _lsblk() if blk is None else blk
    base, out = os.path.join(root, "sys/block"), []
    for name in sorted(os.listdir(base)):
        d = os.path.join(base, name)
        if name.startswith(SKIP_DEVICES) or not os.path.exists(os.path.join(d, "size")):
            continue
        if name.startswith("dm-"):
            # Only LVM volumes. Other device mapper devices (multipath, crypt) are left out.
            if _text(os.path.join(d, "dm/uuid")).startswith("LVM-") and _text(os.path.join(d, "size")) != "0":
                out.append(_entry("lvm", name, d, blk, {"lv": TOKEN.sub("_", _text(os.path.join(d, "dm/name")))}))
            continue
        if name.startswith("md"):
            uuid = re.sub(r"[^A-Za-z0-9]", "_", _text(os.path.join(d, "md/uuid")).replace("-", ""))
            if _text(os.path.join(d, "size")) != "0":
                out.append(_entry("raid", name, d, blk, {"md_uuid": uuid} if uuid else {}))
            continue
        extra = {}
        rotational = _text(os.path.join(d, "queue/rotational"))
        if rotational in ("0", "1"):
            extra["rotational"] = rotational == "1"
        for field, files in (("serial", ("serial", "device/serial")), ("wwn", ("wwid", "device/wwid"))):
            value = _token(*(os.path.join(d, f) for f in files))
            if value:
                extra[field] = value
        out.append(_entry("disk", name, d, blk, extra))
        for part in sorted(os.listdir(d)):
            p = os.path.join(d, part)
            if part.startswith(name) and os.path.exists(os.path.join(p, "partition")):
                out.append(_entry("partition", part, p, blk, {"parent": name}))
    return out


def hardware(iface, root="/", blk=None):
    """The facts a worker's discovery post holds, for this admin node, plus os. iface is its internal interface."""
    net = os.path.join(root, "sys/class/net")
    cpuinfo = _text(os.path.join(root, "proc/cpuinfo")).splitlines()
    facts = {"mac": _text(os.path.join(net, iface, "address")), "arch": os.uname().machine,
             "cpu_cores": sum(1 for line in cpuinfo if line.startswith("processor"))}
    mhz = next((line.split(":")[1] for line in cpuinfo if line.startswith("cpu MHz")), None)
    if mhz:
        facts["cpu_mhz"] = int(float(mhz))
    mem = next((line.split()[1] for line in _text(os.path.join(root, "proc/meminfo")).splitlines()
                if line.startswith("MemTotal:")), None)
    if mem:
        facts["memory_bytes"] = int(mem) * 1024
    dmi = os.path.join(root, "sys/class/dmi/id")
    model = " ".join(filter(None, (_text(os.path.join(dmi, "sys_vendor")), _text(os.path.join(dmi, "product_name")))))
    model = re.sub(r'[^ -~]|["\\]', "", model).strip()
    if model:
        facts["model"] = model[:128]
    facts["disks"] = disks(root, blk)
    pci, gpus = os.path.join(root, "sys/bus/pci/devices"), []
    for slot in sorted(os.listdir(pci)) if os.path.isdir(pci) else []:
        if _text(os.path.join(pci, slot, "class")).startswith("0x03"):
            gpus.append({"slot": slot, "vendor_id": _text(os.path.join(pci, slot, "vendor"))[2:],
                         "device_id": _text(os.path.join(pci, slot, "device"))[2:]})
    facts["gpus"] = gpus
    # Physical NICs other than the internal one. Bridges, bonds and tunnels are virtual.
    physical = [n for n in os.listdir(net)
                if n not in ("lo", iface) and "/virtual/" not in os.path.realpath(os.path.join(net, n))]
    # An interface without an Ethernet address (a tunnel) is left out, as the worker parser refuses it.
    macs = (_text(os.path.join(net, n, "address")) for n in physical)
    facts["other_macs"] = sorted(m for m in macs if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", m))
    pretty = re.search(r'^PRETTY_NAME="?([^"\n]*)"?$', _text(os.path.join(root, "etc/os-release")), re.M)
    if pretty:
        facts["os"] = pretty.group(1)[:128]
    return facts


def report_hardware(conn, node):
    """Write the hardware of this admin node, read through its internal interface. Every pass sets hw_checked_at."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT internal_iface FROM admin_nodes WHERE node_id = %s", (node,))
        row = cur.fetchone()
    if row is None:
        return
    facts = hardware(row[0])
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE admin_nodes SET hw_facts = %s, hw_checked_at = now() WHERE node_id = %s",
                    (json.dumps(facts), node))


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    interval = float(os.environ.get("NODE_SYNC_INTERVAL", "30"))
    lost_after = float(os.environ.get("LOST_AFTER", "300"))
    node = own_node_id()
    conn = None
    while True:
        try:
            items = k3s_api("/api/v1/nodes")["items"]
            found = k3s_nodes(items)
        except (OSError, ValueError, KeyError) as exc:
            log.warning("k3s API not usable, no change: %s", exc)
            items = found = None
        try:
            states = service_states()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("service states not readable: %s", exc)
            states = None
        try:
            if conn is None or conn.closed:
                conn = connect(os.environ["NODE_SYNC_DSN"])
            backup, backup_detail = backup_state()
            try:
                disk, disk_detail = disk_state()
            except (OSError, ValueError) as exc:
                disk, disk_detail = "unknown", {"error": str(exc)[:300]}
            build, build_detail = build_state()
            # Three missed passes, and the time a pass may take, before the dashboard calls the row old.
            report_services(conn, node, dict(states or {}, backup=backup, disk=disk, build=build), 3 * interval + 15,
                            {"backup": backup_detail, "disk": disk_detail, "build": build_detail})
            try:
                report_hardware(conn, node)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                log.warning("hardware not readable: %s", exc)
            if found is not None:
                n = sync(conn, found)
                if n:
                    log.info("%d worker row(s) changed, %d k3s node(s) seen", n, len(found))
                lost, back = mark_lost(conn, lost_after)
                if lost:
                    log.info("not Ready for %ds, now lost: %s", lost_after, ", ".join(lost))
                if back:
                    log.info("Ready again, now active: %s", ", ".join(back))
                for name, pool in set_pools(conn, items):
                    log.info("pool label of %s: %s", name, pool or "removed")
            with conn, conn.cursor() as cur:
                for mac, address in reservations.reserve(cur):
                    log.info("reserved %s for configured worker %s", address, mac)
            gone = prune(conn)
            if gone:
                log.info("deleted %d stale discovered node(s): %s", len(gone), ", ".join(gone))
        except psycopg2.Error as exc:
            log.warning("database error, retry: %s", exc)
            conn = None
        time.sleep(interval)


if __name__ == "__main__":
    main()
