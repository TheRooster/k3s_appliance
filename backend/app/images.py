"""Operator worker images (specs/worker-images-plan.md, step 5). Each upload is a new version that cannot change:
  POST   /api/images                                  declares name, kernel_args and per arch the files by role
                                                      (kernel, initrd and any other) with size and sha256, and
                                                      optional kernel_args. The server picks version = highest + 1.
  PUT    /api/images/<id>/files/<arch>/<role>?offset  appends a chunk of up to 8 MB to the staging file of one file
  POST   /api/images/<id>/finish                      checks size, sha256 and type of every file, moves them under
                                                      images/<name>/<version>/<arch>/ and sets the state ready
  GET    /api/images                                  versions with state, sizes and the pools that use each
  DELETE /api/images/<id>                             refused while a pool uses the version
A pool gets a version through PUT /api/pools/<name>/image, which takes ready versions only. Every route needs a
session (auth.guard_api). Create, finish and delete write an audit_log row.

Staging is images/.staging/<id>/<arch>/<role>. It is on the filesystem of the images, so the move is a rename, and it
gets the SELinux label of ipxe_root, which nginx reads. The installer makes .staging mode 0700 for the backend user,
so nginx cannot serve a file that is not checked yet.

The functions above the routes hold the rules and touch no database."""
import hashlib
import os
import re
import shutil

from flask import Blueprint, current_app, jsonify, request, session
from psycopg2.extras import Json

from appliance_common import IMAGE_CHANNEL, kernel_args, node_id

from . import audit
from .db import get_db
from .ipxe import IMAGE_FILE, discovery_image
from .permissions import requires
from .pools import ARCHES, LIVE_SECONDS
from .validate import Invalid

bp = Blueprint("images", __name__, url_prefix="/api/images")

# Every architecture has a kernel and an initrd. Other roles (root, modloop, apkovl) are names that the kernel
# arguments point at with {url:<role>}.
REQUIRED_ROLES = ("kernel", "initrd")
MAX_ROLES = 8
# The external nginx allows the same body size on the chunk route only.
CHUNK_BYTES = 8 * 2 ** 20
# Free space that an upload leaves for the database, logs and other uploads.
RESERVE_BYTES = 2 ** 30
# The same rule as the worker_images_name check of migration 0023.
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SHA256 = re.compile(r"[0-9a-f]{64}")


def parse_kernel_args(value, roles):
    """The kernel arguments, or raise Invalid (appliance_common.kernel_args has the rules)."""
    try:
        return kernel_args.check(value, roles)
    except ValueError as exc:
        raise Invalid(str(exc)) from None


def _parse_file(arch, role, f):
    if not isinstance(f, dict) or set(f) != {"name", "size", "sha256"}:
        raise Invalid("%s %s needs name, size and sha256" % (arch, role))
    if not isinstance(f["name"], str) or not IMAGE_FILE.fullmatch(f["name"]):
        raise Invalid("%s %s name must be letters, digits, . _ - with no leading dot, 128 at most" % (arch, role))
    if isinstance(f["size"], bool) or not isinstance(f["size"], int) or f["size"] < 1:
        raise Invalid("%s %s size must be a number of bytes" % (arch, role))
    if not isinstance(f["sha256"], str) or not SHA256.fullmatch(f["sha256"].lower()):
        raise Invalid("%s %s sha256 must be 64 hex digits" % (arch, role))
    return f["name"], f["size"], f["sha256"].lower()


def parse_image(body):
    """Validated name, kernel_args and arches of a new version. Each arch keeps the file name of each role, the
    declared sizes and sums, and its own kernel arguments, which ipxe.py adds after the image's:
    {"aarch64": {"files": {"kernel": "vmlinuz", ...}, "size": {"kernel": 123, ...}, "sha256": {"kernel": "ab..", ...},
                 "kernel_args": ""}}"""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    name = body.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise Invalid("name must be lowercase letters, digits and dashes, 63 characters at most")
    arches = body.get("arches")
    if not isinstance(arches, dict) or not arches or set(arches) - set(ARCHES):
        raise Invalid("arches must map one or more of %s to their files" % ", ".join(ARCHES))
    out = {}
    for arch, declared in arches.items():
        if not isinstance(declared, dict) or set(declared) - {"files", "kernel_args"}:
            raise Invalid("%s takes files and kernel_args" % arch)
        files = declared.get("files")
        if not isinstance(files, dict) or set(REQUIRED_ROLES) - set(files) or len(files) > MAX_ROLES:
            raise Invalid("%s needs files with a kernel and an initrd, %d roles at most" % (arch, MAX_ROLES))
        entry = {"files": {}, "size": {}, "sha256": {}}
        for role in sorted(files):
            if not isinstance(role, str) or not kernel_args.ROLE.fullmatch(role):
                raise Invalid("%s role %r must be lowercase letters, digits and _" % (arch, role))
            entry["files"][role], entry["size"][role], entry["sha256"][role] = _parse_file(arch, role, files[role])
        # The files of one architecture share one directory.
        if len(set(entry["files"].values())) != len(files):
            raise Invalid("the files of %s need different names" % arch)
        entry["kernel_args"] = parse_kernel_args(declared.get("kernel_args", ""), entry["files"])
        out[arch] = entry
    # The image's own arguments go to every architecture, so they name only roles that every one has.
    common = set.intersection(*(set(entry["files"]) for entry in out.values()))
    return {"name": name, "kernel_args": parse_kernel_args(body.get("kernel_args", ""), common), "arches": out}


def declared_bytes(arches):
    return sum(sum(entry["size"].values()) for entry in arches.values())


def type_problem(arch, role, head):
    """Why the first bytes of a kernel or an initrd do not fit its role, or None. iPXE loads these 2, so their type
    is checked. The other roles are files that the initramfs fetches, and their sha256 is the check."""
    if role == "kernel":
        if arch == "x86_64":
            ok = head[0x202:0x206] == b"HdrS"  # bzImage boot protocol header
        else:
            # An arm64 Image, an EFI zboot image, or a gzip Image as Rocky 9 ships it. iPXE boots all 3.
            ok = head[0x38:0x3c] == b"ARM\x64" or head[:2] + head[4:8] == b"MZzimg" or head[:2] == b"\x1f\x8b"
        return None if ok else "is not a Linux kernel for %s" % arch
    if role == "initrd":
        magics = (b"\x1f\x8b", b"\x28\xb5\x2f\xfd", b"\xfd7zXZ\x00", b"\x02\x21\x4c\x18", b"070701", b"070702",
                  b"070707")
        return None if head.startswith(magics) else "is not a gzip, zstd, xz, lz4 or cpio initramfs"
    return None


def file_problem(arch, role, path, size, sha256):
    """Why a staged file does not match what was declared, or None. Reads the whole file once."""
    try:
        actual = os.path.getsize(path)
    except FileNotFoundError:
        return "is not uploaded"
    if actual != size:
        return "has %d of %d bytes" % (actual, size)
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        head = f.read(4096)
        digest.update(head)
        for block in iter(lambda: f.read(2 ** 20), b""):
            digest.update(block)
    if digest.hexdigest() != sha256:
        return "has sha256 %s, declared %s" % (digest.hexdigest(), sha256)
    return type_problem(arch, role, head)


def images_dir():
    return os.path.join(current_app.config["IPXE_ROOT"], "images")


def staging_path(image_id, arch=None, role=None):
    parts = [images_dir(), ".staging", str(image_id)] + [p for p in (arch, role) if p]
    return os.path.join(*parts)


def version_dir(name, version, arch=None):
    return os.path.join(images_dir(), name, str(version), *([arch] if arch else []))


def _size(path):
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def _row(r):
    image_id, name, version, state, arches, kernel_args, created_by, created_at, pools, copies, nodes = r
    files = {}
    for arch, entry in arches.items():
        files[arch] = {"files": {}, "kernel_args": entry["kernel_args"]}
        for role, file_name in entry["files"].items():
            if state == "ready":
                uploaded = entry["size"][role]
            else:
                uploaded = _size(staging_path(image_id, arch, role))
            files[arch]["files"][role] = {"name": file_name, "size": entry["size"][role],
                                          "sha256": entry["sha256"][role], "uploaded": uploaded}
    return {"id": image_id, "name": name, "version": version, "state": state, "kernel_args": kernel_args,
            "arches": files, "bytes": declared_bytes(arches), "created_by": created_by,
            "created_at": created_at.isoformat(), "pools": pools, "copies": copies, "nodes": nodes}


@bp.get("")
@requires("Image", "read")
def list_images():
    db = get_db()
    with db, db.cursor() as cur:
        # copies: the admin nodes with every file. nodes: the workers that booted the version last.
        cur.execute("SELECT i.image_id, i.name, i.version, i.state, i.arches, i.kernel_args, i.created_by, "
                    "i.created_at, "
                    "coalesce(array_agg(p.name ORDER BY p.name) FILTER (WHERE p.name IS NOT NULL), '{}'), "
                    "array(SELECT c.node_id FROM image_copies c WHERE c.image_id = i.image_id ORDER BY c.node_id), "
                    "(SELECT count(*) FROM worker_nodes w WHERE w.boot_image_id = i.image_id) "
                    "FROM worker_images i LEFT JOIN node_pools p ON p.image_id = i.image_id "
                    "GROUP BY i.image_id ORDER BY i.name, i.version")
        rows = [_row(r) for r in cur.fetchall()]
        # The admin nodes that must hold a version before a pool gets it (pools.assign_image).
        cur.execute("SELECT node_id FROM image_hosts WHERE seen_at > now() - make_interval(secs => %s) "
                    "ORDER BY node_id", (LIVE_SECONDS,))
        hosts = [r[0] for r in cur.fetchall()]
        found = discovery_image(cur)
        return jsonify(images=rows, hosts=hosts, discovery_id=found["image_id"] if found else None)


@bp.post("")
@requires("Image", "write")
def create_image():
    try:
        image = parse_image(request.get_json(silent=True))
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    need = declared_bytes(image["arches"])
    free = shutil.disk_usage(images_dir()).free
    if need + RESERVE_BYTES > free:
        return jsonify(error="the files need %d bytes and 1 GiB spare, the disk has %d bytes free" % (need, free)), 507
    db = get_db()
    with db, db.cursor() as cur:
        # One create per name at a time, so 2 uploads cannot pick the same version.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("image " + image["name"],))
        cur.execute("SELECT coalesce(max(version), 0) + 1 FROM worker_images WHERE name = %s", (image["name"],))
        version = cur.fetchone()[0]
        cur.execute("INSERT INTO worker_images (name, version, arches, kernel_args, created_by) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING image_id",
                    (image["name"], version, Json(image["arches"]), image["kernel_args"], session["user"]))
        image_id = cur.fetchone()[0]
        audit.record(cur, "image_create", "image %s version %d" % (image["name"], version),
                     {"image_id": image_id, "kernel_args": image["kernel_args"],
                      "sha256": {arch: entry["sha256"] for arch, entry in image["arches"].items()}})
    return jsonify(id=image_id, name=image["name"], version=version, state="uploading"), 201


@bp.put("/<int:image_id>/files/<arch>/<role>")
@requires("Image", "write")
def upload_chunk(image_id, arch, role):
    """Appends the body at offset, which must be the size staged so far. A client that lost an answer sends the
    chunk again and gets 409 with the offset to go on from."""
    if arch not in ARCHES or not kernel_args.ROLE.fullmatch(role):
        return jsonify(error="arch must be one of %s, and the role a declared one" % ", ".join(ARCHES)), 404
    offset = request.args.get("offset", "")
    if not offset.isdigit():
        return jsonify(error="offset must be the byte offset of the chunk"), 400
    length = request.content_length
    if length is None:
        return jsonify(error="Content-Length required"), 411
    if length > CHUNK_BYTES:
        return jsonify(error="a chunk is at most %d bytes" % CHUNK_BYTES), 413
    db = get_db()
    with db, db.cursor() as cur:
        # The row lock puts the chunks of one image in order, and keeps finish and delete out while one is written.
        cur.execute("SELECT state, arches FROM worker_images WHERE image_id = %s FOR UPDATE", (image_id,))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown image"), 404
        if row[0] != "uploading":
            return jsonify(error="the image is ready and cannot change. Upload a new version."), 409
        if arch not in row[1] or role not in row[1][arch]["files"]:
            return jsonify(error="the image declared no %s %s file" % (arch, role)), 404
        size = row[1][arch]["size"][role]
        path = staging_path(image_id, arch, role)
        staged = _size(path)
        if int(offset) != staged:
            return jsonify(error="the next chunk starts at offset %d" % staged, offset=staged, size=size), 409
        if staged + length > size:
            return jsonify(error="the chunk ends past the declared size of %d bytes" % size), 400
        # Read from the WSGI input: Werkzeug 2.3 and later apply the app's 64 KB limit to request.stream, and only
        # Flask 3.1 can raise it per request. Debian 12 ships Flask 2.2, Ubuntu 24.04 Flask 3.0.
        data = request.environ["wsgi.input"].read(length)
        if len(data) != length:
            return jsonify(error="the body is shorter than Content-Length"), 400
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        try:
            with open(path, "ab") as f:
                f.write(data)
        except OSError as exc:
            # The file may hold part of the chunk. The next try learns the offset from the 409.
            return jsonify(error="cannot write the chunk: %s" % exc.strerror), 507
    return jsonify(offset=staged + length, size=size)


@bp.post("/<int:image_id>/finish")
@requires("Image", "write")
def finish_image(image_id):
    """Checks every file, then moves it into place and sets the state ready. A file that was moved already is
    checked where it is, so a finish that failed after the moves can run again."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT name, version, state, arches FROM worker_images WHERE image_id = %s FOR UPDATE",
                    (image_id,))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown image"), 404
        name, version, state, arches = row
        if state != "uploading":
            return jsonify(error="the image is ready already"), 409
        moves, problems = [], []
        for arch, entry in sorted(arches.items()):
            for role, file_name in sorted(entry["files"].items()):
                path = staging_path(image_id, arch, role)
                dest = os.path.join(version_dir(name, version, arch), file_name)
                if not os.path.exists(path) and os.path.exists(dest):
                    path = dest
                problem = file_problem(arch, role, path, entry["size"][role], entry["sha256"][role])
                if problem:
                    problems.append("%s %s %s %s" % (arch, role, file_name, problem))
                moves.append((path, dest))
        if problems:
            return jsonify(error=problems[0], problems=problems), 422
        for path, dest in moves:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.chmod(path, 0o644)  # nginx reads it
            os.replace(path, dest)
        cur.execute("UPDATE worker_images SET state = 'ready' WHERE image_id = %s", (image_id,))
        # The files are on this node. The image sync service of every other admin node pulls them from here.
        cur.execute("INSERT INTO image_copies (image_id, node_id) SELECT %s, node_id FROM admin_nodes "
                    "WHERE node_id = %s ON CONFLICT DO NOTHING", (image_id, node_id()))
        cur.execute("SELECT pg_notify(%s, '')", (IMAGE_CHANNEL,))
        audit.record(cur, "image_finish", "image %s version %d" % (name, version), {"image_id": image_id})
    shutil.rmtree(staging_path(image_id), ignore_errors=True)
    return jsonify(id=image_id, name=name, version=version, state="ready")


@bp.delete("/<int:image_id>")
@requires("Image", "delete")
def delete_image(image_id):
    db = get_db()
    with db, db.cursor() as cur:
        # The row lock waits for an assign that holds the row FOR SHARE, so the pool check below sees it.
        cur.execute("SELECT name, version FROM worker_images WHERE image_id = %s FOR UPDATE", (image_id,))
        row = cur.fetchone()
        if row is None:
            return jsonify(error="unknown image"), 404
        name, version = row
        found = discovery_image(cur)
        if found and found["image_id"] == image_id:
            return jsonify(error="discovery boots this version, the newest built-in Alpine"), 409
        cur.execute("SELECT name FROM node_pools WHERE image_id = %s ORDER BY name", (image_id,))
        pools = [r[0] for r in cur.fetchall()]
        if pools:
            return jsonify(error="pools %s use this version. Assign another first." % ", ".join(pools),
                           pools=pools), 409
        cur.execute("DELETE FROM worker_images WHERE image_id = %s", (image_id,))
        audit.record(cur, "image_delete", "image %s version %d" % (name, version), {"image_id": image_id})
    # After the commit: a failure here leaves files that no row names, never a row without files.
    # The image sync service of every other admin node removes its copy an hour later.
    shutil.rmtree(version_dir(name, version), ignore_errors=True)
    shutil.rmtree(staging_path(image_id), ignore_errors=True)
    try:
        os.rmdir(os.path.join(images_dir(), name))
    except OSError:
        pass  # other versions of the name remain
    return "", 204
