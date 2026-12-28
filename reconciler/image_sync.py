"""Copies worker image versions between admin nodes (specs/worker-images-plan.md, step 6).
One process per admin node: python3 -m reconciler.image_sync

A pass runs at startup, on each NOTIFY on IMAGE_CHANNEL, and every IMAGE_SYNC_INTERVAL seconds (default 60):
- image_hosts gets this node with the time, so the assign API knows which nodes run this service.
- A ready version without an image_copies row for this node is checked here. Files that are missing or differ
  come from the internal nginx of an admin node with a copy, through .staging, with size and sha256 checked.
  When every file matches, the row is written.
- A version directory under images/ that no worker_images row names goes, once it is GRACE_SECONDS old. The
  grace covers a finish or an Alpine registration whose row is not committed yet.
Needs ADMIN_DSN. IPXE_ROOT defaults to /srv/ipxe. Runs as the backend user, which owns images/.
"""
import hashlib
import logging
import os
import select
import shutil
import time
import urllib.request

import psycopg2

from appliance_common import IMAGE_CHANNEL, node_id
from appliance_common.db import connect

log = logging.getLogger("image_sync")
GRACE_SECONDS = 3600
BLOCK = 2 ** 20


def file_matches(path, size, sha256):
    if not os.path.isfile(path) or os.path.getsize(path) != size:
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(BLOCK), b""):
            digest.update(block)
    return digest.hexdigest() == sha256


def download(url, dest, size, sha256):
    """Fetch url into dest and check it. Returns None, or why the copy is unusable."""
    digest, got = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(url, timeout=30) as resp, open(dest, "wb") as f:
            for block in iter(lambda: resp.read(BLOCK), b""):
                got += len(block)
                if got > size:
                    return "is larger than %d bytes" % size
                digest.update(block)
                f.write(block)
    except OSError as exc:
        return "could not be fetched: %s" % exc
    if got != size:
        return "has %d of %d bytes" % (got, size)
    if digest.hexdigest() != sha256:
        return "has sha256 %s" % digest.hexdigest()
    return None


def copy_version(images, image_id, name, version, arches, peers):
    """Make every file of the version present and correct here. Returns None, or the first problem."""
    staging = os.path.join(images, ".staging", "sync-%d" % image_id)
    try:
        for arch, entry in sorted(arches.items()):
            directory = os.path.join(images, name, str(version), arch)
            for role, file_name in sorted(entry["files"].items()):
                size, sha256 = entry["size"][role], entry["sha256"][role]
                dest = os.path.join(directory, file_name)
                if file_matches(dest, size, sha256):
                    continue
                if not peers:
                    return "no other admin node has %s %s" % (arch, file_name)
                os.makedirs(os.path.join(staging, arch), mode=0o700, exist_ok=True)
                part = os.path.join(staging, arch, file_name)
                problem = None
                for peer in peers:
                    url = "http://%s/ipxe/images/%s/%d/%s/%s" % (peer, name, version, arch, file_name)
                    problem = download(url, part, size, sha256)
                    if problem is None:
                        break
                    log.warning("%s %s", url, problem)
                if problem:
                    return "%s %s %s" % (arch, file_name, problem)
                os.makedirs(directory, mode=0o755, exist_ok=True)
                os.chmod(part, 0o644)  # nginx reads it
                os.replace(part, dest)
        return None
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def remove_orphans(images, known, now):
    """Delete version directories that no row names and that nothing touched for GRACE_SECONDS."""
    for name in sorted(os.listdir(images)):
        if name.startswith(".") or not os.path.isdir(os.path.join(images, name)):
            continue
        for version in sorted(os.listdir(os.path.join(images, name))):
            path = os.path.join(images, name, version)
            if (name, version) in known or now - os.path.getmtime(path) < GRACE_SECONDS:
                continue
            log.info("removing %s, no image row names it", path)
            shutil.rmtree(path, ignore_errors=True)


def sync(conn, me, images):
    """One pass. Returns a short summary for the log."""
    with conn, conn.cursor() as cur:
        # The admin_join role adds the row of a new admin node at the end of its first install.
        cur.execute("SELECT 1 FROM admin_nodes WHERE node_id = %s", (me,))
        if cur.fetchone() is None:
            return "%s is not in admin_nodes yet" % me
        cur.execute("INSERT INTO image_hosts (node_id, seen_at) VALUES (%s, now()) "
                    "ON CONFLICT (node_id) DO UPDATE SET seen_at = now()", (me,))
        cur.execute("SELECT name, version FROM worker_images")
        known = {(r[0], str(r[1])) for r in cur.fetchall()}
        cur.execute("SELECT i.image_id, i.name, i.version, i.arches FROM worker_images i WHERE i.state = 'ready' "
                    "AND NOT EXISTS (SELECT 1 FROM image_copies c WHERE c.image_id = i.image_id AND c.node_id = %s) "
                    "ORDER BY i.image_id", (me,))
        missing = cur.fetchall()
    copied, failed = 0, 0
    for image_id, name, version, arches in missing:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT host(a.internal_ip) FROM image_copies c JOIN admin_nodes a ON a.node_id = c.node_id "
                        "WHERE c.image_id = %s AND c.node_id <> %s ORDER BY c.copied_at", (image_id, me))
            peers = [r[0] for r in cur.fetchall()]
        problem = copy_version(images, image_id, name, version, arches, peers)
        if problem:
            log.warning("image %s version %d: %s", name, version, problem)
            failed += 1
            continue
        with conn, conn.cursor() as cur:
            # The version may have gone while its files came. The row then cannot be written, and the
            # directory goes after the grace period.
            cur.execute("INSERT INTO image_copies (image_id, node_id) SELECT %s, %s "
                        "WHERE EXISTS (SELECT 1 FROM worker_images WHERE image_id = %s) ON CONFLICT DO NOTHING",
                        (image_id, me, image_id))
        log.info("image %s version %d: copied", name, version)
        copied += 1
    remove_orphans(images, known, time.time())
    return "%d copied, %d failed" % (copied, failed)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    me = node_id()
    images = os.path.join(os.environ.get("IPXE_ROOT", "/srv/ipxe"), "images")
    interval = int(os.environ.get("IMAGE_SYNC_INTERVAL", "60"))
    while True:
        conns = []
        try:
            conn = connect(os.environ["ADMIN_DSN"])
            conns.append(conn)
            listen = connect(os.environ["ADMIN_DSN"])
            conns.append(listen)
            listen.autocommit = True
            listen.cursor().execute("LISTEN " + IMAGE_CHANNEL)
            while True:
                log.info("pass: %s", sync(conn, me, images))
                if select.select([listen], [], [], interval)[0]:
                    listen.poll()
                    listen.notifies.clear()
        except psycopg2.Error as exc:
            log.warning("database: %s, connecting again in 5 s", exc)
            for c in conns:
                c.close()
            time.sleep(5)


if __name__ == "__main__":
    main()
