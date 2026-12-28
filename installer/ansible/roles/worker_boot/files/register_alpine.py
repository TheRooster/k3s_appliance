"""Register built-in Alpine as an image version (specs/generic-worker-ops-plan.md, R3).
Usage: register_alpine.py --ipxe-root DIR --flavor F --repo URL --kernel-args ARGS --owner USER --default-pool NAME
       ARCH...

The netboot files of each architecture are in IPXE_ROOT/alpine/<arch>/, the apkovl is IPXE_ROOT/alpine/apkovl.tar.gz.
When the files or the kernel arguments differ from the newest version that the installer registered, a new version
gets the next number. Its files are hard links under IPXE_ROOT/images/alpine/<version>/<arch>/, which is where nginx
serves every image. Every admin node runs this: the first one adds the row, and each one places its own links.

Pools: a new version moves the default pool when that pool is on an earlier installer version, and every pool without
an image gets the newest. Pools that an operator set stay where they are.
Reads the database from ADMIN_DSN. Prints "changed" when anything changed."""
import argparse
import hashlib
import os
import pwd
import shutil
import sys

import psycopg2
from psycopg2.extras import Json

from appliance_common import kernel_args

NAME, CREATOR = "alpine", "installer"


def sums(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(2 ** 20), b""):
            digest.update(block)
    return os.path.getsize(path), digest.hexdigest()


def desired(cache, flavor, arches):
    """The arches entry of worker_images for these files, and the source path of each file."""
    out, sources = {}, {}
    for arch in arches:
        files = {"kernel": "vmlinuz-" + flavor, "initrd": "initramfs-" + flavor, "modloop": "modloop-" + flavor,
                 "apkovl": "apkovl.tar.gz"}
        entry = {"files": files, "size": {}, "sha256": {}, "kernel_args": ""}
        for role, name in files.items():
            path = os.path.join(cache, name) if role == "apkovl" else os.path.join(cache, arch, name)
            entry["size"][role], entry["sha256"][role] = sums(path)
            sources[(arch, role)] = path
        out[arch] = entry
    return out, sources


def owned_dir(path, owner):
    os.makedirs(path, mode=0o755, exist_ok=True)
    os.chown(path, owner.pw_uid, owner.pw_gid)


def place(images, version, entry_by_arch, sources, owner):
    """Hard links to the cached files. The backend user owns the directories, so it can delete the version."""
    changed = False
    owned_dir(os.path.join(images, NAME), owner)
    owned_dir(os.path.join(images, NAME, str(version)), owner)
    for arch, entry in entry_by_arch.items():
        directory = os.path.join(images, NAME, str(version), arch)
        owned_dir(directory, owner)
        for role, name in entry["files"].items():
            dest = os.path.join(directory, name)
            if os.path.exists(dest) and os.path.samefile(dest, sources[(arch, role)]):
                continue
            if os.path.exists(dest):
                os.unlink(dest)
            try:
                os.link(sources[(arch, role)], dest)
            except OSError:
                shutil.copy2(sources[(arch, role)], dest)
            changed = True
    return changed


def main():
    parser = argparse.ArgumentParser()
    for opt in ("--ipxe-root", "--flavor", "--repo", "--kernel-args", "--owner", "--default-pool"):
        parser.add_argument(opt, required=True)
    parser.add_argument("arches", nargs="+")
    args = parser.parse_args()
    cache, images = os.path.join(args.ipxe_root, "alpine"), os.path.join(args.ipxe_root, "images")
    owner = pwd.getpwnam(args.owner)
    arches, sources = desired(cache, args.flavor, args.arches)
    line = "alpine_repo=%s modloop={url:modloop} apkovl={url:apkovl}" % args.repo
    if args.kernel_args.strip():
        line += " " + args.kernel_args.strip()
    try:
        kernel_args.check(line, {"kernel", "initrd", "modloop", "apkovl"})
    except ValueError as exc:
        sys.exit("ALPINE_KERNEL_ARGS: %s" % exc)
    changed = False
    conn = psycopg2.connect(os.environ["ADMIN_DSN"])
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("image " + NAME,))
        cur.execute("SELECT image_id, version, arches, kernel_args FROM worker_images WHERE name = %s "
                    "AND created_by = %s AND state = 'ready' ORDER BY version DESC", (NAME, CREATOR))
        rows = cur.fetchall()
        if rows and rows[0][2] == arches and rows[0][3] == line:
            image_id, version = rows[0][0], rows[0][1]
        else:
            cur.execute("SELECT coalesce(max(version), 0) + 1 FROM worker_images WHERE name = %s", (NAME,))
            version = cur.fetchone()[0]
            place(images, version, arches, sources, owner)
            cur.execute("INSERT INTO worker_images (name, version, arches, kernel_args, state, created_by) "
                        "VALUES (%s, %s, %s, %s, 'ready', %s) RETURNING image_id",
                        (NAME, version, Json(arches), line, CREATOR))
            image_id = cur.fetchone()[0]
            cur.execute("INSERT INTO audit_log (username, action, object, detail) VALUES (%s, %s, %s, %s)",
                        (CREATOR, "image_register", "image %s version %d" % (NAME, version),
                         Json({"image_id": image_id, "kernel_args": line})))
            cur.execute("UPDATE node_pools SET image_id = %s WHERE name = %s AND image_id = ANY(%s)",
                        (image_id, args.default_pool, [r[0] for r in rows]))
            changed = True
        changed = place(images, version, arches, sources, owner) or changed
        cur.execute("UPDATE node_pools SET image_id = %s WHERE image_id IS NULL", (image_id,))
        changed = changed or cur.rowcount > 0
    if changed:
        print("changed")


if __name__ == "__main__":
    main()
