"""Per-node bootstrap script (design doc 5.3). The script is the operation library (common_ops.py, then every
init adapter file <init>_ops.py) plus the call sequence rendered from the config_templates row
('bootstrap-script', 'default') against worker_nodes.pre_config. Every node gets the same library, and the node
picks the adapter of its own init system. The script is built when asked and not stored."""
import hashlib
import hmac
import json
import os
import secrets
import ssl
import string
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import Blueprint, Response, current_app, jsonify, request
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment
from psycopg2.extras import Json

from appliance_common import tokens

from . import auth, leases
from .db import get_db
from .validate import DISK_REF, HOSTNAME

APP = "bootstrap-script"
TEMPLATE = "default"
bp = Blueprint("bootstrap", __name__)
bp.before_request(auth.internal_only)


class Unavailable(Exception):
    """The script cannot be built. The message says why."""


# A join token lives this long. The node fetches k3s and joins within a few minutes of its script.
JOIN_TOKEN_TTL = timedelta(minutes=15)
# The kubelet port: metrics-server reads every kubelet, and it may run on a worker.
KUBELET_PORT = 10250
_LOWER = string.ascii_lowercase + string.digits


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


def legacy_node_password(agent_token, node_id):
    """The node password of a node made before migration 0033. k3s keeps its hash, so the node keeps it."""
    return hmac.new(agent_token.encode(), b"node-password:" + node_id.encode(), hashlib.sha256).hexdigest()


def join_token(settings, node_id):
    """Create a k3s bootstrap token that ends after JOIN_TOKEN_TTL, with the fields of `k3s token create`, and
    return the token a node joins with. The k3s token controller deletes it when it ends. The CA hash part of the
    agent token pins the cluster CA, as the agent token does."""
    token_id = "".join(secrets.choice(_LOWER) for _ in range(6))
    token_secret = "".join(secrets.choice(_LOWER) for _ in range(16))
    ends = datetime.now(timezone.utc) + JOIN_TOKEN_TTL
    body = {"apiVersion": "v1", "kind": "Secret", "type": "bootstrap.kubernetes.io/token",
            "metadata": {"name": "bootstrap-token-" + token_id, "namespace": "kube-system"},
            "stringData": {"token-id": token_id, "token-secret": token_secret,
                           "expiration": ends.strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "description": "k8s-appliance boot of node %s" % node_id,
                           "usage-bootstrap-authentication": "true", "usage-bootstrap-signing": "true",
                           "auth-extra-groups": "system:bootstrappers:k3s:default-node-token"}}
    try:
        with open(settings["api_token_file"]) as f:
            bearer = f.read().strip()
        req = urllib.request.Request(settings["api"] + "/api/v1/namespaces/kube-system/secrets",
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + bearer,
                                              "Content-Type": "application/json"})
        ctx = ssl.create_default_context(cafile=settings["api_ca_file"])
        urllib.request.urlopen(req, timeout=10, context=ctx).close()
    except (OSError, ValueError) as exc:
        raise Unavailable("the k3s API did not create a join token: %s" % exc) from None
    agent = settings.get("agent_token") or ""
    pin = agent.split("::", 1)[0] + "::" if "::" in agent else ""
    return "%s%s.%s" % (pin, token_id, token_secret)


def node_ready(settings, name):
    """True when k3s calls node `name` Ready. The node controller of k3s judges that with its own clock: a node
    whose kubelet stopped renewing its lease is not Ready after 40 s. A node that k3s does not know is not Ready.
    Raises Unavailable when the k3s API does not answer."""
    try:
        with open(settings["api_token_file"]) as f:
            bearer = f.read().strip()
        req = urllib.request.Request(settings["api"] + "/api/v1/nodes/" + urllib.parse.quote(name, safe=""),
                                     headers={"Authorization": "Bearer " + bearer})
        ctx = ssl.create_default_context(cafile=settings["api_ca_file"])
        with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
            node = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise Unavailable("the k3s API did not return node %s: HTTP %d" % (name, exc.code)) from None
    except (OSError, ValueError) as exc:
        raise Unavailable("the k3s API did not return node %s: %s" % (name, exc)) from None
    conditions = (node.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def build_context(node_id, label, pre, settings, complete_url, pool="kube", pool_labels=None, node_password=None):
    for m in pre.get("mounts", []):
        if not DISK_REF.match(m["disk"]):
            raise Unavailable("disk name %r is not safe to use" % m["disk"])
    hostname = label if label and HOSTNAME.match(label) else "node-" + node_id[:8]
    if not settings.get("k3s_server") or not settings.get("k3s_token") or not node_password:
        raise Unavailable("the admin node has no k3s join settings")
    server = urlsplit(settings["k3s_server"])
    return {
        "node_id": node_id, "hostname": hostname,
        "mounts": pre.get("mounts", []),
        "k3s_server": settings["k3s_server"], "k3s_token": settings["k3s_token"],
        "k3s_version": settings.get("k3s_version") or None,
        # Stable per node, so a rebooted node passes the k3s node password check under the same name.
        "node_password": node_password,
        # Pods may reach the k3s API and the kubelets on the internal network, and nothing else there.
        "internal_cidr": settings["internal_cidr"],
        "open_ports": sorted({server.port or 443, KUBELET_PORT}),
        # node-sync adds the pool key, which a kubelet may not set (appliance_common.lb.POOL_LABEL).
        "labels": dict(pool_labels or {}, **{"appliance/node-id": node_id}),
        "complete_url": complete_url,
    }


def _library(lib_dir):
    """common_ops.py, then every other *_ops.py in name order, joined into one text."""
    try:
        names = sorted(n for n in os.listdir(lib_dir) if n.endswith("_ops.py") and n != "common_ops.py")
        if not names:
            raise OSError("no init adapter")
        parts = []
        for name in ["common_ops.py"] + names:
            with open(os.path.join(lib_dir, name)) as f:
                parts.append(f.read().rstrip("\n"))
    except OSError:
        raise Unavailable("the operation library is incomplete in %s" % lib_dir) from None
    return "\n\n\n".join(parts) + "\n\n\n"


def render_script(node_id, settings, lib_dir, complete_url):
    """Return the script text for node_id. Raise Unavailable instead of returning a partial script.
    settings["k3s_token"] is the join token of this boot."""
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT w.label, w.pre_config, w.pool, p.labels, w.node_password FROM worker_nodes w "
                    "JOIN node_pools p ON p.name = w.pool WHERE w.node_id = %s", (node_id,))
        row = cur.fetchone()
        if row is None:
            raise Unavailable("unknown node")
        label, pre, pool, pool_labels, node_password = row
        if pre is None:
            raise Unavailable("the node has no pre_config")
        if node_password is None:
            # A node made before migration 0033 keeps the password that k3s already holds the hash of.
            node_password = legacy_node_password(settings["agent_token"], node_id)
            cur.execute("UPDATE worker_nodes SET node_password = %s WHERE node_id = %s AND node_password IS NULL",
                        (node_password, node_id))
        cur.execute("SELECT template FROM config_templates WHERE app_name = %s AND app_version = %s",
                    (APP, TEMPLATE))
        tpl = cur.fetchone()
    if tpl is None:
        raise Unavailable("no bootstrap template is stored")
    library = _library(lib_dir)
    try:
        context = build_context(node_id, label, pre, settings, complete_url, pool, pool_labels, node_password)
        calls = _env().from_string(tpl[0]).render(**context)
    except Unavailable:
        raise
    except Exception as exc:
        raise Unavailable("template does not render: %s" % exc) from exc
    # The node boots with these labels, so a later pool change knows which ones to remove. node-sync gives the
    # pool key only to the k3s node of this name, which k3s ties to the node password of this row.
    with db, db.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET labels_applied = %s, k8s_name = %s WHERE node_id = %s",
                    (Json(pool_labels), context["hostname"], node_id))
    return library + calls


def settings_from(cfg):
    """The join settings without a join token. fetch adds the token of the boot as k3s_token."""
    return {"k3s_server": cfg["K3S_SERVER_URL"], "agent_token": cfg["K3S_AGENT_TOKEN"],
            "k3s_version": cfg["K3S_VERSION"], "internal_cidr": cfg["INTERNAL_CIDR"],
            "api": cfg["K3S_API"], "api_token_file": cfg["K3S_API_TOKEN_FILE"], "api_ca_file": cfg["K3S_API_CA_FILE"]}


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
    settings = settings_from(current_app.config)
    try:
        # The script carries a join token of this boot only. The agent token joins any node at any time.
        settings["k3s_token"] = join_token(settings, node_id)
        script = render_script(node_id, settings, current_app.config["BOOTSTRAP_LIB_DIR"],
                               "http://%s/inventory/complete" % current_app.config["INTERNAL_IP"])
    except Unavailable as exc:
        return jsonify(error=str(exc)), 409
    if not tokens.consume(db, token):
        return jsonify(error="not found"), 404      # another fetch of this token got there first
    return Response(script, mimetype="text/x-python", headers={"Cache-Control": "no-store"})
