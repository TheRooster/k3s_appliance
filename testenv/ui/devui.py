"""The web UI with demo data, for work on the pages. Started by devui.sh.

The backend, its migrations and its database are the real ones. What is not here is replaced:
  nginx              a WSGI wrapper adds the proxy header. The server binds 127.0.0.1 only.
  node sync          simulate() writes the service states. Kea on admin2 is down.
  the join service   simulate() walks each queued operation through its states. Nothing reaches a cluster.
  Patroni            members() answers for it. admin2 is the leader.
  Kea                lease4 is empty, so Reboot answers "no current DHCP lease" and opens no connection."""
import base64
import hashlib
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid

import psycopg2
from psycopg2.extras import Json
from werkzeug.security import generate_password_hash
from werkzeug.serving import run_simple

from reconciler import node_sync

USER, PASSWORD = "admin", "appliance"
GIB = 2 ** 30
STEP_SECONDS = 2


def connect():
    return psycopg2.connect(os.environ["ADMIN_DSN"])


def ssh_key(seed):
    """A well-formed ed25519 public key line that belongs to nobody."""
    blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + hashlib.sha256(seed.encode()).digest()
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


def fingerprint(key):
    digest = hashlib.sha256(base64.b64decode(key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def disk(name, gib, ssd, **more):
    return dict({"name": name, "kind": "disk", "size_bytes": int(gib * GIB), "rotational": not ssd,
                 "serial": "S" + hashlib.sha256(name.encode()).hexdigest()[:11].upper()}, **more)


def facts(ip, cores, gib, model, disks, **more):
    return dict({"ip": ip, "cpu_cores": cores, "cpu_mhz": 2900, "memory_bytes": int(gib * GIB), "arch": "x86_64",
                 "model": model, "disks": disks}, **more)


def manifest(kind, name):
    return "apiVersion: %s\nkind: %s\nmetadata:\n  name: %s\n" % (
        "apps/v1" if kind in ("Deployment", "DaemonSet") else "v1", kind, name)


def seed(cur):
    """One example of every state that the pages can show."""
    ago = "now() - make_interval(mins => %s)"
    cur.execute("INSERT INTO admin_users (username, password_hash) VALUES (%s, %s)",
                (USER, generate_password_hash(PASSWORD)))
    # A user with fewer permissions, to see the pages without the buttons of the workers and admin roles.
    cur.execute("INSERT INTO admin_users (username, password_hash) VALUES ('deployer', %s)",
                (generate_password_hash(PASSWORD),))
    cur.execute("INSERT INTO user_roles (username, role) VALUES (%s, 'admin'), ('deployer', 'apps')", (USER,))
    # A role of the operator's own: one pool and the nodes in it.
    cur.execute("INSERT INTO roles (name, description) VALUES ('gpu-team', 'the gpu pool and its nodes')")
    cur.execute("INSERT INTO role_permissions (role, object, action, scope) VALUES "
                "('gpu-team', 'Pool', 'read', 'gpu'), ('gpu-team', 'Pool', 'write', 'gpu'), "
                "('gpu-team', 'Node', 'read', 'gpu'), ('gpu-team', 'Node', 'write', 'gpu')")
    for name in ("shop", "ml"):
        cur.execute("INSERT INTO namespaces (name, created_by) VALUES (%s, %s)", (name, USER))

    for n, (host, prio, mins) in enumerate((("admin1", 150, 43200), ("admin2", 140, 30240), ("admin3", 130, 2880))):
        cur.execute("INSERT INTO admin_nodes (node_id, hostname, internal_ip, internal_iface, vrrp_priority, "
                    "ssh_host_key, joined_at) VALUES (%s, %s, %s, 'eth1', %s, %s, " + ago + ")",
                    (host, host, "10.20.0.%d" % (3 + n), prio, ssh_key(host), mins))
        # What k8s-node-sync reports: the facts of a discovery post, mountpoints and the operating system.
        root = [dict(disk("nvme0n1", 476, True), ptable=True),
                {"name": "nvme0n1p1", "kind": "partition", "parent": "nvme0n1", "size_bytes": GIB // 2,
                 "fstype": "vfat", "uuid": "7A1C-90E%d" % n, "mountpoint": "/boot/efi"},
                {"name": "nvme0n1p2", "kind": "partition", "parent": "nvme0n1", "size_bytes": 475 * GIB,
                 "fstype": "ext4", "uuid": "0f3b7a52-0%d" % n, "mountpoint": "/"}]
        hw = dict(facts("10.20.0.%d" % (3 + n), 8, 32, "PowerEdge R250", root), mac="3c:ec:ef:10:00:0%d" % (1 + n),
                  os="Debian GNU/Linux 12 (bookworm)")
        cur.execute("UPDATE admin_nodes SET hw_facts = %s, hw_checked_at = now() - make_interval(secs => %s) "
                    "WHERE node_id = %s", (Json(hw), 20 * n, host))

    cur.execute("UPDATE node_pools SET next_number = 5 WHERE name = 'kube'")
    pools = (
        ("storage", 3, {"tier": "storage", "example.com/backup": "nightly"}, {"min_disks": 3, "min_memory_gib": 32},
         [{"mountpoint": "/var/lib/rancher", "fstype": "ext4", "ssd": True},
          {"mountpoint": "/var/lib/data", "fstype": "xfs", "min_size_gib": 1000, "ssd": False}]),
        ("gpu", 2, {"accelerator": "nvidia"}, {"discrete_gpu": True, "gpu_contains": "nvidia"},
         [{"mountpoint": "/var/lib/rancher", "fstype": "ext4", "min_size_gib": 200}]),
        ("edge", 1, {}, {"arch": "aarch64"}, []))
    for name, number, labels, rules, mounts in pools:
        cur.execute("INSERT INTO node_pools (name, next_number, labels, rules, mounts) VALUES (%s, %s, %s, %s, %s)",
                    (name, number, Json(labels), Json(rules), Json(mounts)))

    images = seed_images(cur)

    small = [disk("nvme0n1", 476, True)]
    big = [disk("sda", 447, True), disk("sdb", 3726, False), disk("sdc", 3726, False)]
    parts = [disk("sda", 931, True, ptable=True),
             {"name": "sda1", "kind": "partition", "parent": "sda", "size_bytes": GIB // 2, "fstype": "vfat",
              "uuid": "7A1C-90EE"},
             {"name": "sda2", "kind": "partition", "parent": "sda", "size_bytes": 930 * GIB, "held": True,
              "fstype": "LVM2_member", "partuuid": "0f3b7a52-02"},
             {"name": "dm-0", "kind": "lvm", "parent": "sda2", "size_bytes": 600 * GIB, "lv": "vg0-data"}]
    tesla = [{"slot": "0000:01:00.0", "vendor_id": "10de", "device_id": "1eb8", "discrete": True,
              "make": "NVIDIA Corporation", "model": "TU104GL [Tesla T4]"}]
    ready = {"state": "ready", "tools": True, "host_key": fingerprint(ssh_key("worker"))}
    root_mount = [{"disk": "serial:" + small[0]["serial"], "mountpoint": "/var/lib/rancher", "fstype": "ext4"}]
    workers = (
        # hostname, mac, pool, status, k8s_ready, configured, minutes since seen, facts
        ("kube-1", "00:22:72:10:00:01", "kube", "active", True, True, 0,
         facts("10.20.0.41", 8, 32, "OptiPlex 7090", small)),
        ("kube-2", "00:22:72:10:00:02", "kube", "active", True, True, 0,
         facts("10.20.0.42", 8, 32, "OptiPlex 7090", small)),
        ("kube-3", "00:22:72:10:00:03", "kube", "active", False, True, 6,
         facts("10.20.0.43", 8, 16, "OptiPlex 7080", small)),
        ("kube-4", "00:22:72:10:00:04", "kube", "lost", False, True, 1900,
         facts("10.20.0.44", 4, 16, "NUC8i5BEH", small)),
        ("storage-1", "3c:ec:ef:20:00:01", "storage", "active", True, True, 0,
         facts("10.20.0.51", 32, 128, "X11DPi-N", big)),
        ("storage-2", "3c:ec:ef:20:00:02", "storage", "active", True, True, 0,
         facts("10.20.0.52", 32, 128, "X11DPi-N", big)),
        ("gpu-1", "3c:ec:ef:30:00:01", "gpu", "active", True, True, 0,
         facts("10.20.0.61", 48, 256, "PowerEdge R740", small, gpus=tesla)),
        ("edge-lab-with-a-long-hostname", "dc:a6:32:40:00:01", "edge", "pre_config", None, True, 1,
         dict(facts("10.20.0.71", 4, 8, "Raspberry Pi 4 Model B", small, ssh=ready), arch="aarch64")),
        (None, "3c:ec:ef:20:00:03", "kube", "pre_config", None, False, 0,
         facts("10.20.0.80", 32, 128, "X11DPi-N", big, ssh=ready, other_macs=["3c:ec:ef:20:00:13"])),
        (None, "00:22:72:10:00:05", "kube", "pre_config", None, False, 0,
         facts("10.20.0.81", 8, 32, "OptiPlex 7090", parts, ssh={"state": "installing", "tools": False})),
        (None, "3c:ec:ef:30:00:02", "kube", "pre_config", None, False, 2,
         facts("10.20.0.82", 48, 256, "PowerEdge R740", big, gpus=tesla, ssh={"state": "no-keys", "tools": True})))
    ids = {}
    for n, (host, mac, pool, status, is_ready, configured, seen, hw) in enumerate(workers):
        ids[host or mac] = node_id = str(uuid.uuid4())
        cur.execute("INSERT INTO worker_nodes (node_id, current_mac, label, pool, status, k8s_ready, pre_config, "
                    "hw_facts, last_seen_at, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, " + ago + ", " + ago + ", now())",
                    (node_id, mac, host, pool, status, is_ready,
                     Json({"mounts": root_mount if hw["disks"] is small else []})
                     if configured else None,
                     Json(hw), seen, 20000 - 1500 * n if host else 20 - n))
        # kube-1 booted the older Alpine before its pool moved on, so it needs a reboot.
        booted = {"kube": "alpine 1" if host == "kube-1" else "alpine 2", "storage": "debian13 1", "gpu": "rocky9 1",
                  "edge": None}[pool] if status in ("active", "lost") else None
        if booted:
            cur.execute("UPDATE worker_nodes SET boot_image_id = %s WHERE node_id = %s", (images[booted], node_id))

    for label, mins in (("alice-laptop", 14400), ("ops@bastion", 700)):
        cur.execute("INSERT INTO worker_ssh_keys (label, public_key, fingerprint, created_by, created_at) "
                    "VALUES (%s, %s, %s, %s, " + ago + ")",
                    (label, ssh_key(label), fingerprint(ssh_key(label)), USER, mins))

    ops = (("remove_worker", str(uuid.uuid4()), "kube-old", "done", "finished",
            "worker kube-old removed, k3s node kube-old powered off and deleted", 400),
           ("remove_worker", ids["kube-3"], "kube-3", "failed", "finished", "drain of kube-3 did not finish, the node "
            "stays in service: error when evicting pods/\"db-0\" -n \"shop\": Cannot evict pod as it would violate the "
            "pod's disruption budget.", 90),
           ("relabel_worker", ids["storage-1"], "storage-1", "done", "finished",
            "pool storage: 3 labels set, 0 removed on storage-1", 200),
           ("remove_admin", "admin4", None, "done", "finished", "admin4 removed", 600))
    for kind, target, name, state, progress, message, mins in ops:
        cur.execute("INSERT INTO node_ops (kind, target, target_name, controller, state, progress, message, "
                    "created_by, created_at) VALUES (%s, %s, %s, 'admin1', %s, %s, %s, %s, " + ago + ")",
                    (kind, target, name, state, progress, message, USER, mins))

    joins = (("10.20.0.5", "done", "admin3", "admin3 joined", 1300, -1200),
             ("10.20.0.6", "failed", "admin5", "site.yml failed at task: wait for etcd to report 4 members", 500, -480),
             ("10.20.0.7", "requested", "admin6", None, 3, 600))
    for address, state, host, message, mins, left in joins:
        cur.execute("INSERT INTO admin_join_tokens (token_hash, address, controller, created_by, state, hostname, "
                    "internal_iface, ssh_host_key, message, created_at, expires_at) "
                    "VALUES (%s, %s, 'admin1', %s, %s, %s, 'eth1', %s, %s, " + ago +
                    ", now() + make_interval(mins => %s))",
                    (secrets.token_hex(32), address, USER, state, host, ssh_key(host), message, mins, left))

    apps = (
        ("shop", "shop", "kube", "deployed", None,
         [("database-claim", "PersistentVolumeClaim", "applied", None),
          ("web", "Deployment", "applied", None), ("web-service", "Service", "applied", None)]),
        ("inference", "ml", "gpu", "failed", "manifest server: Deployment server was not ready within 300 s: 0 of 1 "
         "updated replicas are available",
         [("server", "Deployment", "invalid", "Deployment server was not ready within 300 s"),
          ("server-service", "Service", "saved", None)]),
        ("monitoring", "default", None, "deployed", None, [("agent", "DaemonSet", "applied", None)]),
        ("draft", "shop", "storage", "idle", None, []))
    for app, namespace, pool, state, message, items in apps:
        cur.execute("INSERT INTO apps (name, namespace, pool, state, message, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (app, namespace, pool, state, message, USER))
        for position, (name, kind, mstate, mmessage) in enumerate(items):
            text = manifest(kind, name)
            cur.execute("INSERT INTO manifests (app, name, type, position, content, applied, state, message, "
                        "created_by) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (app, name, kind, position, text, None if mstate == "saved" else text, mstate, mmessage,
                         USER))

    services = (("shop", "web", "shop", "active", None, None, "192.168.50.20", ((80, 30080), (443, 30443))),
                ("ml", "server", "inference", "refused", "PortInUse",
                 "port 443 of 192.168.50.20 belongs to shop/web", None, ()),
                ("default", "legacy", None, "ignored", None, "the Service names another loadBalancerClass", None, ()))
    for namespace, name, app, state, reason, message, address, ports in services:
        cur.execute("INSERT INTO lb_services (namespace, name, app, state, reason, message, address) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)", (namespace, name, app, state, reason, message, address))
        for port, node_port in ports:
            cur.execute("INSERT INTO lb_listeners (address, port, namespace, name, node_port) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (address, port, namespace, name, node_port))

    for app in ("haproxy", "iptables", "keepalived", "nginx"):
        for node in ("admin1", "admin2", "admin3"):
            error = ("haproxy -c failed: [ALERT] cannot bind socket (Address already in use) for [192.168.50.20:443]"
                     if (app, node) == ("haproxy", "admin3") else None)
            cur.execute("INSERT INTO config_apply_status (app_name, node_id, status, applied_at, error_message) "
                        "VALUES (%s, %s, %s, now() - interval '12 minutes', %s)",
                        (app, node, "error" if error else "ok", error))


def finish(cur, kind, target, name):
    """The database result of an operation that worked."""
    app, _, item = target.partition(":")[2].partition("/")
    if kind == "remove_worker":
        cur.execute("DELETE FROM worker_node_mac_history WHERE node_id::text = %s", (target,))
        cur.execute("DELETE FROM worker_nodes WHERE node_id::text = %s", (target,))
    elif kind == "remove_admin":
        cur.execute("DELETE FROM admin_nodes WHERE node_id = %s", (target,))
        cur.execute("DELETE FROM config_apply_status WHERE node_id = %s", (target,))
        cur.execute("DELETE FROM admin_services WHERE node_id = %s", (target,))
    elif kind == "apply_manifest":
        cur.execute("UPDATE manifests SET state = 'applied', message = NULL, applied = content, updated_at = now() "
                    "WHERE app = %s AND name = %s", (app, item))
    elif kind == "delete_manifest":
        cur.execute("DELETE FROM manifests WHERE app = %s AND name = %s", (app, item))
    elif kind == "deploy_app":
        cur.execute("UPDATE manifests SET state = 'applied', message = NULL, applied = content WHERE app = %s", (app,))
        cur.execute("UPDATE apps SET state = 'deployed', message = NULL, updated_at = now() WHERE name = %s", (app,))
    elif kind == "delete_app":
        cur.execute("DELETE FROM manifests WHERE app = %s", (app,))
        cur.execute("DELETE FROM apps WHERE name = %s", (app,))
    return "%s of %s finished (simulated)" % (kind.replace("_", " "), name or target)


def service_state(node, service):
    return "failed" if (node, service) == ("admin2", "kea") else "active"


def backup_state(node):
    """admin1 backed up 5 hours ago, admin2 failed, the others have none yet."""
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 5 * 3600))
    if node == "admin1":
        return "ok", {"state": "ok", "at": at, "dir": "/var/backups/k8s-appliance/demo", "bytes": "4718592",
                      "kept": "7"}
    if node == "admin2":
        return "failed", {"state": "failed", "at": at, "step": "postgres", "error": "pg_dumpall: connection refused"}
    return "none", {}


def disk_state(node):
    """admin1 has room, admin2 is low on /var, the others are full."""
    gib = 2 ** 30
    if node == "admin1":
        return "ok", {"mounts": [{"path": "/", "size": 64 * gib, "avail": 41 * gib, "used_pct": 35.9}]}
    if node == "admin2":
        return "low", {"mounts": [{"path": "/", "size": 64 * gib, "avail": 30 * gib, "used_pct": 53.1},
                                  {"path": "/var", "size": 200 * gib, "avail": 34 * gib, "used_pct": 83.0}]}
    return "full", {"mounts": [{"path": "/", "size": 32 * gib, "avail": 2 * gib, "used_pct": 93.8}]}


def simulate_once(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT node_id FROM admin_nodes")
        nodes = [r[0] for r in cur.fetchall()]
    for node in nodes:
        states = {s: service_state(node, s) for s in node_sync.SERVICES}
        # admin1 runs a newer build, as in the middle of an upgrade.
        build = {"build": ("1f" if node == "admin1" else "0e") * 32}
        node_sync.report_services(conn, node, dict(states, backup=backup_state(node)[0], disk=disk_state(node)[0],
                                                   build="ok"), 105,
                                  {"backup": backup_state(node)[1], "disk": disk_state(node)[1], "build": build})
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET last_seen_at = now() WHERE k8s_ready")
        cur.execute("SELECT op_id, kind, target, target_name FROM node_ops WHERE state = 'running' FOR UPDATE")
        for op_id, kind, target, name in cur.fetchall():
            cur.execute("UPDATE node_ops SET state = 'done', progress = 'finished', message = %s WHERE op_id = %s",
                        (finish(cur, kind, target, name), op_id))
        cur.execute("UPDATE node_ops SET state = 'running', controller = 'admin1', progress = 'working (simulated)' "
                    "WHERE state = 'requested'")
        cur.execute("UPDATE admin_join_tokens SET state = 'done', progress = 'finished', message = hostname || "
                    "' joined (simulated)' WHERE state = 'running' "
                    "RETURNING hostname, address, internal_iface, ssh_host_key")
        for row in cur.fetchall():
            cur.execute("INSERT INTO admin_nodes (node_id, hostname, internal_ip, internal_iface, ssh_host_key, "
                        "vrrp_priority) VALUES (%s, %s, %s, %s, %s, 120) ON CONFLICT DO NOTHING", (row[0],) + row)
        cur.execute("UPDATE admin_join_tokens SET state = 'running', progress = 'running site.yml (simulated)' "
                    "WHERE state = 'confirmed'")


def simulate():
    conn = connect()
    while True:
        time.sleep(STEP_SECONDS)
        try:
            simulate_once(conn)
        except psycopg2.Error as exc:
            print("simulator: %s" % exc, file=sys.stderr)
            if conn.closed:
                return


def prepare(reset):
    """Migrate, and seed a database that holds no user yet."""
    conn = connect()
    if reset:
        with conn, conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    with conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS lease4 (address bigint PRIMARY KEY, hwaddr bytea, state int, "
                    "expire timestamptz)")
        cur.execute("SELECT count(*) FROM admin_users")
        if not cur.fetchone()[0]:
            seed(cur)
    conn.close()


def members(_ip):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT node_id FROM admin_nodes ORDER BY internal_ip")
        names = [r[0] for r in cur.fetchall()]
    leader = "admin2" if "admin2" in names else names[0]
    return [{"name": n, "role": "leader" if n == leader else "replica",
             "state": "running" if n == leader else "streaming"} for n in names]


def image_files(roles):
    """An arches entry of worker_images for roles {role: (file name, MiB)}. The sums are made up."""
    return {"files": {r: n for r, (n, _) in roles.items()},
            "size": {r: mib * 2 ** 20 for r, (_, mib) in roles.items()},
            "sha256": {r: hashlib.sha256(n.encode()).hexdigest() for r, (n, _) in roles.items()}, "kernel_args": ""}


def seed_images(cur):
    """Worker image versions (worker images plan, step 8). Returns {"name version": image_id}."""
    alpine = {"kernel": ("vmlinuz-lts", 12), "initrd": ("initramfs-lts", 18), "modloop": ("modloop-lts", 110),
              "apkovl": ("apkovl.tar.gz", 1)}
    debian = {"kernel": ("vmlinuz", 36), "initrd": ("initrd", 41), "root": ("root.squashfs", 167)}
    rocky = {"kernel": ("vmlinuz", 13), "initrd": ("initrd", 52), "root": ("root.squashfs", 129)}
    arch = {"kernel": ("vmlinuz", 17), "initrd": ("initrd", 56), "root": ("airootfs.sfs", 320)}
    alpine_args = ("alpine_repo=http://dl-cdn.alpinelinux.org/alpine/v3.21/main modloop={url:modloop} "
                   "apkovl={url:apkovl}")
    both = {"x86_64": image_files(alpine), "aarch64": image_files(alpine)}
    versions = (
        # name, version, arches, kernel arguments, state, created by, days ago, admin nodes with a copy
        ("alpine", 1, both, alpine_args, "ready", "installer", 40, ("admin1", "admin2", "admin3")),
        ("alpine", 2, both, alpine_args, "ready", "installer", 9, ("admin1", "admin2", "admin3")),
        ("debian13", 1, {"aarch64": image_files(debian)}, "boot=live components fetch={url:root}", "ready", USER, 20,
         ("admin1", "admin2", "admin3")),
        ("debian13", 2, {"aarch64": image_files(debian)}, "boot=live components fetch={url:root}", "ready", USER, 0,
         ("admin1", "admin2")),
        ("rocky9", 1, {"aarch64": image_files(rocky)}, "root=live:{url:root}", "ready", USER, 15,
         ("admin1", "admin2", "admin3")),
        ("arch", 1, {"x86_64": image_files(arch)}, "archiso_http_srv={base_url}../ archisobasedir=.", "uploading", USER,
         0, ()))
    ids = {}
    for name, version, arches, args, state, by, days, copies in versions:
        cur.execute("INSERT INTO worker_images (name, version, arches, kernel_args, state, created_by, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, now() - make_interval(days => %s)) RETURNING image_id",
                    (name, version, Json(arches), args, state, by, days))
        ids["%s %d" % (name, version)] = image_id = cur.fetchone()[0]
        for node in copies:
            cur.execute("INSERT INTO image_copies (image_id, node_id) VALUES (%s, %s)", (image_id, node))
    for node in ("admin1", "admin2", "admin3"):
        cur.execute("INSERT INTO image_hosts (node_id, seen_at) VALUES (%s, now() + interval '1 year')", (node,))
    for pool, image in (("kube", "alpine 2"), ("storage", "debian13 1"), ("gpu", "rocky9 1"), ("edge", "alpine 2")):
        cur.execute("UPDATE node_pools SET image_id = %s WHERE name = %s", (ids[image], pool))
    return ids


def make_app(state):
    files = {"node-id": "admin1\n", "appliance_ssh_key.pub": ssh_key("appliance") + "\n"}
    for name, text in files.items():
        with open(os.path.join(state, name), "w") as f:
            f.write(text)
    # Uploaded worker images land here, as under /srv/ipxe on an admin node.
    os.makedirs(os.path.join(state, "ipxe", "images", ".staging"), exist_ok=True)
    secret = secrets.token_hex(16)
    # The key is fixed, so a restart keeps the browser signed in.
    os.environ.update(SECRET_KEY="devui", PROXY_SECRET=secret, INTERNAL_CIDR="10.20.0.0/24", INTERNAL_IP="10.20.0.2",
                      K3S_SERVER_URL="https://10.20.0.2:6443", K3S_AGENT_TOKEN="unused",
                      NODE_ID_FILE=os.path.join(state, "node-id"), IPXE_ROOT=os.path.join(state, "ipxe"),
                      APPLIANCE_SSH_PUBKEY=os.path.join(state, "appliance_ssh_key.pub"))
    from app import create_app, nodes, status
    status.fetch_members = members
    if not nodes._ouis():
        nodes._ouis = lambda: {"002272": "American Micro-Fuel Device Corp.", "3CECEF": "Super Micro Computer, Inc.",
                               "DCA632": "Raspberry Pi Trading Ltd"}
    app = create_app()
    app.config["SESSION_COOKIE_SECURE"] = False     # plain HTTP on localhost
    inner = app.wsgi_app

    def with_proxy_headers(environ, start_response):
        environ.update(HTTP_X_APPLIANCE_PROXY=secret, HTTP_X_APPLIANCE_LISTENER="external",
                       HTTP_X_FORWARDED_FOR=environ.get("REMOTE_ADDR", ""))
        return inner(environ, start_response)
    app.wsgi_app = with_proxy_headers
    return app


def main():
    state, port = sys.argv[1], int(sys.argv[2])
    prepare(reset="--reset" in sys.argv[3:])
    app = make_app(state)
    threading.Thread(target=simulate, daemon=True).start()
    print("UI: http://localhost:%d/ui/   user %s, password %s   Ctrl-C stops it" % (port, USER, PASSWORD))
    run_simple("127.0.0.1", port, app, threaded=True)


if __name__ == "__main__":
    main()
