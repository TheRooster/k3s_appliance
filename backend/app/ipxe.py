"""Per-node iPXE script (design doc 5.1 steps 2, 3 and 7). boot.ipxe chains here with the client MAC
and architecture. The answer is one of:
  discovery   unknown node or no pre_config: Alpine netboot, then the fixed discovery script
  real boot   pre_config stored (every boot, active or not): the same Alpine netboot, but the hook fetches a one-use bootstrap script
  image boot  real boot of a node whose pool has an operator image: that image's files, or a console error
Served on the internal listener only, like the inventory API."""
import json
import os
import re

from flask import Blueprint, Response, current_app, request

from appliance_common import tokens

from . import auth, bootstrap, leases
from .db import get_db
from .validate import MAC

bp = Blueprint("ipxe", __name__, url_prefix="/ipxe")
bp.before_request(auth.internal_only)

# An image file name goes into a path and into the iPXE script, so it has no slash, space or leading dot.
IMAGE_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

# iPXE ${buildarch} -> Alpine architecture name
ALPINE_ARCH = {"x86_64": "x86_64", "arm64": "aarch64", "i386": "x86", "arm32": "armv7"}


def _text(body, status=200):
    return Response(body, status=status, mimetype="text/plain", headers={"Cache-Control": "no-store"})


def _manifest():
    path = os.path.join(current_app.config["IPXE_ROOT"], "alpine", "manifest.json")
    with open(path) as f:
        return json.load(f)


def boot_script(base, manifest, arch, script_url):
    entry = manifest["arches"][arch]
    files = "%s/ipxe/alpine/%s" % (base, arch)
    # initrd= names the loaded initrd for the kernel's EFI stub. Older iPXE builds (Debian 12) pass
    # the initrd on UEFI only this way. A BIOS boot ignores it.
    args = ["initrd=" + entry["initrd"], "ip=dhcp", "alpine_repo=" + manifest["repo"], "modloop=%s/%s" % (files, entry["modloop"]),
            "apkovl=%s/ipxe/alpine/apkovl.tar.gz" % base, "k8s_script=" + script_url]
    if manifest.get("kernel_args"):
        args.append(manifest["kernel_args"])
    return "#!ipxe\nkernel %s/%s %s\ninitrd %s/%s\nboot\n" % (
        files, entry["kernel"], " ".join(args), files, entry["initrd"])


def image_problem(ipxe_root, image, arch):
    """Why this image cannot boot a node of this arch, or None."""
    label = "Image %s version %s" % (image["name"], image["version"])
    if image["state"] != "ready":
        return "%s is not ready" % label
    entry = image["arches"].get(arch)
    if not entry:
        return "%s has no %s files" % (label, arch)
    for role in ("kernel", "initrd", "root"):
        name = entry.get(role)
        directory = os.path.join(ipxe_root, "images", image["name"], str(image["version"]), arch)
        if name and not (isinstance(name, str) and IMAGE_FILE.fullmatch(name)):
            return "%s has a bad %s file name for %s" % (label, role, arch)
        if not name or not os.path.isfile(os.path.join(directory, name)):
            return "%s is missing %s for %s" % (label, name or role, arch)
    return None


def image_script(base, image, arch, script_url):
    entry = image["arches"][arch]
    files = "%s/ipxe/images/%s/%s/%s" % (base, image["name"], image["version"], arch)
    # BOOTIF is expanded by iPXE. Arch DHCP races the interface rename without it.
    args = ["initrd=" + entry["initrd"], "ip=dhcp", "BOOTIF=01-${net0/mac:hexhyp}", "k8s_script=" + script_url]
    if image["kernel_args"]:
        extra = image["kernel_args"].replace("{root_url}", "%s/%s" % (files, entry["root"]))
        args.append(extra.replace("{base_url}", files + "/"))
    return "#!ipxe\nkernel %s/%s %s\ninitrd %s/%s\nboot\n" % (
        files, entry["kernel"], " ".join(args), files, entry["initrd"])


@bp.get("/node")
def node():
    mac = request.args.get("mac", "").strip().lower().replace("-", ":")
    # arch is the CPU. buildarch is the iPXE binary, used when the iPXE build has no cpuarch.
    arch = ALPINE_ARCH.get(request.args.get("arch", "")) or ALPINE_ARCH.get(request.args.get("buildarch", ""))
    if not MAC.match(mac) or arch is None:
        return _text("bad request\n", 400)
    base = "http://" + current_app.config["INTERNAL_IP"]
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT w.node_id, w.status, w.pre_config, i.name, i.version, i.arches, i.kernel_args, i.state "
                    "FROM worker_nodes w LEFT JOIN node_pools p ON p.name = w.pool "
                    "LEFT JOIN worker_images i ON i.image_id = p.image_id WHERE w.current_mac = %s", (mac,))
        row = cur.fetchone()
    image = None
    if row and row[2] and row[3] is not None:
        image = dict(zip(("name", "version", "arches", "kernel_args", "state"), row[3:]))
        problem = image_problem(current_app.config["IPXE_ROOT"], image, arch)
        if problem:
            return _text("#!ipxe\necho %s\nsleep 30\nexit 1\n" % problem)
    else:
        try:
            manifest = _manifest()
        except OSError:
            return _text("#!ipxe\necho No Alpine boot files are installed on the admin node\nsleep 30\nexit 1\n")
        if arch not in manifest["arches"]:
            return _text("#!ipxe\necho No Alpine boot files for %s on the admin node\nsleep 30\nexit 1\n" % arch)
    # Workers are ephemeral and boot from the network every time. A node with a stored pre_config
    # gets its real boot on every boot, whatever its status, so nobody reconfigures it.
    if row and row[2]:
        # The token leads to the k3s join secret: only the address leased to this MAC gets one.
        if leases.leased_mac(db) != mac:
            return _text("this address has no current DHCP lease for %s\n" % mac, 403)
        token = bootstrap.new_token()
        tokens.issue(db, str(row[0]), token)
        script_url = "%s/bootstrap/%s" % (base, token)
    else:
        script_url = base + "/ipxe/discover.sh"
    if image:
        return _text(image_script(base, image, arch, script_url))
    return _text(boot_script(base, manifest, arch, script_url))
