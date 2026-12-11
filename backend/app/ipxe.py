"""Per-node iPXE script (design doc 5.1 steps 2, 3 and 7). boot.ipxe chains here with the client MAC
and architecture. The answer is one of:
  discovery   unknown node or no pre_config: Alpine netboot, then the fixed discovery script
  real boot   pre_config stored (every boot, active or not): the same Alpine netboot, but the hook fetches a one-use bootstrap script
Served on the internal listener only, like the inventory API."""
import json
import os
import re

from flask import Blueprint, Response, current_app, request

from appliance_common import tokens

from . import bootstrap, inventory
from .db import get_db

bp = Blueprint("ipxe", __name__, url_prefix="/ipxe")

MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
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


@bp.get("/node")
def node():
    if request.headers.get("X-Appliance-Listener") != "internal":
        return _text("not found\n", 404)
    mac = request.args.get("mac", "").strip().lower().replace("-", ":")
    # arch is the CPU. buildarch is the iPXE binary, used when the iPXE build has no cpuarch.
    arch = ALPINE_ARCH.get(request.args.get("arch", "")) or ALPINE_ARCH.get(request.args.get("buildarch", ""))
    if not MAC.match(mac) or arch is None:
        return _text("bad request\n", 400)
    base = "http://" + current_app.config["INTERNAL_IP"]
    try:
        manifest = _manifest()
    except OSError:
        return _text("#!ipxe\necho No Alpine boot files are installed on the admin node\nsleep 30\nexit 1\n")
    if arch not in manifest["arches"]:
        return _text("#!ipxe\necho No Alpine boot files for %s on the admin node\nsleep 30\nexit 1\n" % arch)

    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT node_id, status, pre_config FROM worker_nodes WHERE current_mac = %s", (mac,))
        row = cur.fetchone()
    db.rollback()
    # Workers are ephemeral and boot from the network every time. A node with a stored pre_config
    # gets its real boot on every boot, whatever its status, so nobody reconfigures it.
    if row and row[2]:
        # The token leads to the k3s join secret: only the address leased to this MAC gets one.
        if inventory.leased_mac(db) != mac:
            return _text("this address has no current DHCP lease for %s\n" % mac, 403)
        token = bootstrap.new_token()
        tokens.issue(db, str(row[0]), token)
        script_url = "%s/bootstrap/%s" % (base, token)
    else:
        script_url = base + "/ipxe/discover.sh"
    return _text(boot_script(base, manifest, arch, script_url))
