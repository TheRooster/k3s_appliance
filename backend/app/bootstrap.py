"""Per-node bootstrap script (design doc 5.3). The script is the operation library for the
node's OS (common_ops.py, then <os>_ops.py) plus the call sequence rendered from the config_templates row
('bootstrap-script', <os>) against worker_nodes.pre_config. A node whose pool has an operator image runs the
systemd library, whatever pre_config says. It is built when asked and not stored."""
import hashlib
import hmac
import os
import secrets

from flask import Blueprint, Response, current_app, jsonify, request
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment
from psycopg2.extras import Json

from appliance_common import tokens

from . import auth, leases
from .db import get_db
from .validate import DISK_REF, HOSTNAME

APP = "bootstrap-script"
bp = Blueprint("bootstrap", __name__)
bp.before_request(auth.internal_only)
PACKAGES = {"alpine": ["curl", "iptables", "ip6tables"]}


class Unavailable(Exception):
    """The script cannot be built. The message says why."""


def _py(value):
    """Python literal for str, int, list and dict values. repr() quotes any string safely."""
    if isinstance(value, (str, int, float, bool, type(None))):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_py(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join("%s: %s" % (_py(k), _py(v)) for k, v in sorted(value.items())) + "}"
    raise TypeError("cannot render %s" % type(value).__name__)


def _env():
    env = SandboxedEnvironment(undefined=StrictUndefined, keep_trailing_newline=True)
    env.filters["py"] = _py
    return env


def new_token():
    """43 URL-safe characters, 256 bits. Fits the nginx allowlist pattern [A-Za-z0-9_-]{32,128}."""
    return secrets.token_urlsafe(32)


def script_os(pre, image_id):
    """The operation library for a node: systemd when its pool has an operator image, else the pre_config OS."""
    return "systemd" if image_id is not None else pre["os"]


def build_context(node_id, label, pre, settings, complete_url, pool="kube", pool_labels=None):
    os_name = pre.get("os")
    for m in pre.get("mounts", []):
        if not DISK_REF.match(m["disk"]):
            raise Unavailable("disk name %r is not safe to use" % m["disk"])
    hostname = label if label and HOSTNAME.match(label) else "node-" + node_id[:8]
    if not settings.get("k3s_server") or not settings.get("k3s_token"):
        raise Unavailable("the admin node has no k3s join settings")
    return {
        "node_id": node_id, "hostname": hostname, "os": os_name,
        "packages": PACKAGES.get(os_name, []),
        "mounts": pre.get("mounts", []),
        "k3s_server": settings["k3s_server"], "k3s_token": settings["k3s_token"],
        "k3s_version": settings.get("k3s_version") or None,
        # Stable per node, so a rebooted node passes the k3s node password check under the same name.
        "node_password": hmac.new(settings["k3s_token"].encode(), b"node-password:" + node_id.encode(),
                                  hashlib.sha256).hexdigest(),
        "labels": dict(pool_labels or {}, **{"appliance/node-id": node_id, "appliance/pool": pool}),
        "complete_url": complete_url,
    }


def _library(lib_dir, os_name):
    """common_ops.py and <os>_ops.py joined into one text, common first."""
    try:
        parts = []
        for name in ("common_ops.py", "%s_ops.py" % os_name):
            with open(os.path.join(lib_dir, name)) as f:
                parts.append(f.read().rstrip("\n"))
    except OSError:
        raise Unavailable("no operation library for %s" % os_name)
    return "\n\n\n".join(parts) + "\n\n\n"


def render_script(node_id, settings, lib_dir, complete_url):
    """Return the script text for node_id. Raise Unavailable instead of returning a partial script."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT w.label, w.pre_config, w.pool, p.labels, p.image_id FROM worker_nodes w "
                    "JOIN node_pools p ON p.name = w.pool WHERE w.node_id = %s", (node_id,))
        row = cur.fetchone()
        if row is None:
            raise Unavailable("unknown node")
        label, pre, pool, pool_labels, image_id = row
        if not pre:
            raise Unavailable("the node has no pre_config")
        pre = dict(pre, os=script_os(pre, image_id))
        cur.execute("SELECT template FROM config_templates WHERE app_name = %s AND app_version = %s",
                    (APP, pre["os"]))
        tpl = cur.fetchone()
    if tpl is None:
        raise Unavailable("no bootstrap template for %s" % pre["os"])
    library = _library(lib_dir, pre["os"])
    try:
        calls = _env().from_string(tpl[0]).render(**build_context(node_id, label, pre, settings, complete_url,
                                                                  pool, pool_labels))
    except Unavailable:
        raise
    except Exception as exc:
        raise Unavailable("template does not render: %s" % exc)
    # The node boots with these labels, so a later pool change knows which ones to remove.
    with db, db.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET labels_applied = %s WHERE node_id = %s", (Json(pool_labels), node_id))
    return library + calls


def settings_from(cfg):
    return {"k3s_server": cfg["K3S_SERVER_URL"], "k3s_token": cfg["K3S_AGENT_TOKEN"],
            "k3s_version": cfg["K3S_VERSION"]}


@bp.get("/bootstrap/<token>")
def fetch(token):
    """Serve the script to the node that holds token. nginx already rejected unlisted tokens.
    The token works once: only the request that removes it gets the script."""
    db = get_db()
    node_id = tokens.lookup(db, token)
    # The node id nginx took from its map must match the database.
    if node_id is None or node_id != request.headers.get("X-Node-Id"):
        return jsonify(error="not found"), 404
    # The token stays valid when the address is wrong, so the real node can still use it.
    with db, db.cursor() as cur:
        cur.execute("SELECT current_mac::text FROM worker_nodes WHERE node_id = %s", (node_id,))
        mac = cur.fetchone()
    if mac is None or leases.leased_mac(db) != mac[0]:
        return jsonify(error="this address has no current DHCP lease for the node's MAC"), 403
    try:
        script = render_script(node_id, settings_from(current_app.config), current_app.config["BOOTSTRAP_LIB_DIR"],
                               "http://%s/inventory/complete" % current_app.config["INTERNAL_IP"])
    except Unavailable as exc:
        return jsonify(error=str(exc)), 409
    if not tokens.consume(db, token):
        return jsonify(error="not found"), 404      # another fetch of this token got there first
    return Response(script, mimetype="text/x-python", headers={"Cache-Control": "no-store"})
