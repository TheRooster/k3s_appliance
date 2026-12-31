"""Per-node iPXE script (design doc 5.1 steps 2, 3 and 7). boot.ipxe chains here with the client MAC
and architecture. Every boot is an image version (worker_images) and a script URL for its hook:
  configured node  a stored pre_config: the image of the node's pool, and a one-use bootstrap script
  discovery        an unknown node or no pre_config: the newest built-in Alpine version, and discover.sh
A version that cannot boot the node gets a console error. Served on the internal listener only, like the
inventory API."""
import os
import re

from flask import Blueprint, Response, current_app, request

from appliance_common import kernel_args, tokens

from . import auth, bootstrap, leases
from .db import get_db
from .validate import MAC

bp = Blueprint("ipxe", __name__, url_prefix="/ipxe")
bp.before_request(auth.internal_only)

# An image file name goes into a path and into the iPXE script, so it has no slash, space or leading dot.
IMAGE_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Discovery is its own flow on built-in Alpine: the newest version that the installer registered.
DISCOVERY_IMAGE, BUILTIN_CREATOR = "alpine", "installer"
IMAGE_COLUMNS = "i.image_id, i.name, i.version, i.arches, i.kernel_args, i.state"

# iPXE ${buildarch} -> the architecture names of worker_images
ARCH_NAMES = {"x86_64": "x86_64", "arm64": "aarch64", "i386": "x86", "arm32": "armv7"}


def _text(body, status=200):
    return Response(body, status=status, mimetype="text/plain", headers={"Cache-Control": "no-store"})


def _image(row):
    return dict(zip(("image_id", "name", "version", "arches", "kernel_args", "state"), row)) if row else None


def discovery_image(cur):
    """The version that discovery boots, or None before the installer registered one."""
    cur.execute("SELECT " + IMAGE_COLUMNS + " FROM worker_images i WHERE i.name = %s AND i.created_by = %s "
                "AND i.state = 'ready' ORDER BY i.version DESC LIMIT 1", (DISCOVERY_IMAGE, BUILTIN_CREATOR))
    return _image(cur.fetchone())


def image_problem(ipxe_root, image, arch):
    """Why this image cannot boot a node of this arch, or None."""
    label = "Image %s version %s" % (image["name"], image["version"])
    if image["state"] != "ready":
        return "%s is not ready" % label
    entry = image["arches"].get(arch)
    if not entry:
        return "%s has no %s files" % (label, arch)
    directory = os.path.join(ipxe_root, "images", image["name"], str(image["version"]), arch)
    # Every name is checked before any of them goes into a path.
    for role, name in sorted(entry["files"].items()):
        if not (isinstance(name, str) and IMAGE_FILE.fullmatch(name)):
            return "%s has a bad %s file name for %s" % (label, role, arch)
    for name in sorted(entry["files"].values()):
        if not os.path.isfile(os.path.join(directory, name)):
            return "%s is missing %s for %s" % (label, name, arch)
    return None


def image_script(base, image, arch, script_url):
    entry = image["arches"][arch]
    files = "%s/ipxe/images/%s/%s/%s" % (base, image["name"], image["version"], arch)
    # initrd= names the loaded initrd for the kernel's EFI stub: older iPXE builds (Debian 12) pass the initrd on UEFI
    # only this way. BOOTIF is expanded by iPXE: the initramfs takes the interface that booted, and Arch DHCP races
    # the interface rename without it.
    args = ["initrd=" + entry["files"]["initrd"], "ip=dhcp", "BOOTIF=01-${net0/mac:hexhyp}", "k8s_script=" + script_url]
    for extra in (image["kernel_args"], entry.get("kernel_args", "")):
        if extra:
            args.append(kernel_args.render(extra, files + "/", entry["files"]))
    return "#!ipxe\nkernel %s/%s %s\ninitrd %s/%s\nboot\n" % (
        files, entry["files"]["kernel"], " ".join(args), files, entry["files"]["initrd"])


def _up_without_reboot(db, node_id, name):
    with db, db.cursor() as cur:
        cur.execute("SELECT 1 FROM node_ops WHERE kind = 'reboot_worker' AND target = %s "
                    "AND state IN ('requested', 'running')", (node_id,))
        if cur.fetchone():
            return False
    return bootstrap.node_ready(bootstrap.settings_from(current_app.config), name)


@bp.get("/node")
def node():
    mac = request.args.get("mac", "").strip().lower().replace("-", ":")
    # arch is the CPU. buildarch is the iPXE binary, used when the iPXE build has no cpuarch.
    arch = ARCH_NAMES.get(request.args.get("arch", "")) or ARCH_NAMES.get(request.args.get("buildarch", ""))
    if not MAC.match(mac) or arch is None:
        return _text("bad request\n", 400)
    base = "http://" + current_app.config["INTERNAL_IP"]
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT w.node_id, w.pre_config, w.pool, w.k8s_name, " + IMAGE_COLUMNS + " FROM worker_nodes w "
                    "LEFT JOIN node_pools p ON p.name = w.pool LEFT JOIN worker_images i ON i.image_id = p.image_id "
                    "WHERE w.current_mac = %s", (mac,))
        row = cur.fetchone()
        configured = row is not None and row[1] is not None
        image = _image(row[4:]) if configured and row[4] is not None else None
        if not configured:
            image = discovery_image(cur)
    if image is None:
        problem = ("Pool %s has no image" % row[2]) if configured else "No built-in Alpine image is registered"
    else:
        problem = image_problem(current_app.config["IPXE_ROOT"], image, arch)
    if problem:
        return _text("#!ipxe\necho %s\nsleep 30\nexit 1\n" % problem)
    # Workers are ephemeral and boot from the network every time. A node with a stored pre_config
    # gets its real boot on every boot, whatever its status, so nobody reconfigures it.
    if configured:
        # A boot script holds the join token and the node password. A node that runs needs neither, so a client that
        # copied its MAC gets nothing while k3s calls it Ready, unless a reboot of it is open (finding 3, fix 2).
        # A node that went down without one boots once k3s stops calling it Ready, at most 40 s later.
        try:
            up = row[3] is not None and _up_without_reboot(db, str(row[0]), row[3])
        except bootstrap.Unavailable as exc:
            return _text("%s\n" % exc, 503)
        if up:
            current_app.logger.warning("boot script for %s refused: k3s node %s is Ready", mac, row[3])
            return _text("k3s node %s is Ready and has no open reboot\n" % row[3], 409)
        # The token leads to the k3s join secret: only the address leased to this MAC gets one.
        if leases.leased_mac(db) != mac:
            return _text("this address has no current DHCP lease for %s\n" % mac, 403)
        token = bootstrap.new_token()
        tokens.issue(db, str(row[0]), token)
        # The version this boot runs, so the UI can show nodes that need a reboot for their pool's version.
        with db, db.cursor() as cur:
            cur.execute("UPDATE worker_nodes SET boot_image_id = %s WHERE node_id = %s", (image["image_id"], row[0]))
        script_url = "%s/bootstrap/%s" % (base, token)
    else:
        script_url = base + "/ipxe/discover.sh"
    return _text(image_script(base, image, arch, script_url))
