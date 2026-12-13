"""Writes the manifests of node pools to the k3s manifest directory. One process: python3 -m reconciler.manifest_sync

Every MANIFEST_SYNC_INTERVAL seconds (default 10) it reads the table manifests and makes the files
appliance-manifest-<name>.yaml in MANIFEST_DIR match the column applied of each manifest, which holds only text that
passed the server side dry run. A manifest that is being deleted or has no row loses its file. Other files in the
directory are never touched. When the database cannot be read it changes nothing. k3s applies the files, and
the same files exist on every admin node. Needs MANIFEST_SYNC_DSN. Optional MANIFEST_DIR (default
/var/lib/rancher/k3s/server/manifests).
"""
import logging
import os
import re
import time

import psycopg2

from appliance_common.db import connect

log = logging.getLogger("manifest_sync")
FILE = re.compile(r"^appliance-manifest-([a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?)\.yaml$")


def filename(name):
    return "appliance-manifest-%s.yaml" % name


def sync_dir(directory, desired):
    """Make the appliance files in directory match desired, a {name: text} dict. Returns (written, removed),
    two sorted lists of names. A file is written whole under another name and renamed, so k3s never reads
    half a manifest."""
    written, removed = [], []
    for name, text in sorted(desired.items()):
        path = os.path.join(directory, filename(name))
        try:
            with open(path) as f:
                if f.read() == text:
                    continue
        except FileNotFoundError:
            pass
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)
        written.append(name)
    for entry in sorted(os.listdir(directory)):
        found = FILE.match(entry)
        if found and found.group(1) not in desired:
            os.remove(os.path.join(directory, entry))
            removed.append(found.group(1))
    return written, removed


def desired_files(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT name, applied FROM manifests WHERE state <> 'deleting' AND applied IS NOT NULL")
        return dict(cur.fetchall())


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    interval = float(os.environ.get("MANIFEST_SYNC_INTERVAL", "10"))
    directory = os.environ.get("MANIFEST_DIR", "/var/lib/rancher/k3s/server/manifests")
    conn = None
    while True:
        try:
            if conn is None or conn.closed:
                conn = connect(os.environ["MANIFEST_SYNC_DSN"])
            desired = desired_files(conn)
            written, removed = sync_dir(directory, desired)
            if written:
                log.info("wrote %s", ", ".join(written))
            if removed:
                log.info("removed %s", ", ".join(removed))
        except psycopg2.Error as exc:
            log.warning("database error, no change: %s", exc)
            conn = None
        except OSError as exc:
            log.warning("cannot write %s, retry: %s", directory, exc)
        time.sleep(interval)


if __name__ == "__main__":
    main()
