"""Flask admin backend. Needs ADMIN_DSN (Postgres on the shared internal address), SECRET_KEY,
PROXY_SECRET, INTERNAL_CIDR, K3S_SERVER_URL and K3S_AGENT_TOKEN."""
import hmac
import os
from datetime import timedelta

import psycopg2
from flask import Flask, Request, current_app, jsonify, request, send_from_directory

from . import (
    admin_join,
    apps,
    audit,
    auth,
    bootstrap,
    db,
    images,
    inventory,
    ipxe,
    loadbalancers,
    namespaces,
    nodes,
    permissions,
    pools,
    roles,
    sshkeys,
    status,
    tls,
    users,
)


class ApiRequest(Request):
    """Manifests are larger than any other body: 256 KiB each, and a new app brings several at once. The external
    nginx takes at most 1 MiB."""
    @property
    def max_content_length(self):
        if self.path.startswith("/api/apps"):
            return 1024 * 1024
        return current_app.config["MAX_CONTENT_LENGTH"]


def create_app():
    app = Flask(__name__)
    app.request_class = ApiRequest
    app.config.update(
        SECRET_KEY=os.environ["SECRET_KEY"],
        SESSION_COOKIE_SECURE=True,      # nginx serves the UI over HTTPS only
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=64 * 1024,  # images.upload_chunk raises it for its route only
        INTERNAL_CIDR=os.environ["INTERNAL_CIDR"],
        REBOOT_PORT=int(os.environ.get("REBOOT_PORT", "7777")),
        INTERNAL_IP=os.environ.get("INTERNAL_IP", ""),
        IPXE_ROOT=os.environ.get("IPXE_ROOT", "/srv/ipxe"),
        K3S_SERVER_URL=os.environ["K3S_SERVER_URL"],
        K3S_AGENT_TOKEN=os.environ["K3S_AGENT_TOKEN"],
        K3S_VERSION=os.environ.get("K3S_VERSION", ""),
        # The k3s API and a service account that may only create Secrets in kube-system, for the join token of a boot.
        K3S_API=os.environ.get("K3S_API", "https://127.0.0.1:6443"),
        K3S_API_TOKEN_FILE=os.environ.get("K3S_API_TOKEN_FILE", "/etc/k8s-appliance/backend-k3s/token"),
        K3S_API_CA_FILE=os.environ.get("K3S_API_CA_FILE", "/etc/k8s-appliance/backend-k3s/ca.crt"),
        BOOTSTRAP_LIB_DIR=os.environ.get("BOOTSTRAP_LIB_DIR", "/opt/k8s-appliance/bootstrap"),
        NODE_ID_FILE=os.environ.get("NODE_ID_FILE", "/etc/k8s-appliance/node-id"),
        PROXY_SECRET=os.environ["PROXY_SECRET"],
        APPLIANCE_SSH_PUBKEY=os.environ.get("APPLIANCE_SSH_PUBKEY", "/etc/k8s-appliance/appliance_ssh_key.pub"),
    )
    app.teardown_appcontext(db.close_db)

    # Any local process reaches the listen port. Only nginx can read the secret, so only its
    # X-Appliance-Listener, X-Real-IP and X-Node-Id headers are believed.
    @app.before_request
    def from_nginx():
        sent = request.headers.get("X-Appliance-Proxy", "")
        if not hmac.compare_digest(sent.encode(), app.config["PROXY_SECRET"].encode()):
            return jsonify(error="not found"), 404
        return None
    app.before_request(auth.guard_api)
    app.before_request(audit.remember_user)
    app.after_request(audit.after_request)
    app.register_blueprint(audit.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(inventory.bp)
    app.register_blueprint(nodes.bp)
    app.register_blueprint(pools.bp)
    app.register_blueprint(images.bp)
    app.register_blueprint(apps.bp)
    app.register_blueprint(loadbalancers.bp)
    app.register_blueprint(sshkeys.bp)
    app.register_blueprint(users.bp)
    app.register_blueprint(roles.bp)
    app.register_blueprint(namespaces.bp)
    app.register_blueprint(tls.bp)
    app.register_blueprint(status.bp)
    app.register_blueprint(bootstrap.bp)
    app.register_blueprint(ipxe.bp)
    app.register_blueprint(admin_join.ui)
    app.register_blueprint(admin_join.node)

    app.register_error_handler(permissions.Denied, permissions.denied)

    @app.errorhandler(psycopg2.OperationalError)
    def database_down(_exc):
        return jsonify(error="database unavailable"), 503

    # The pages and their shared files hold no data. The API needs a login, which the page script asks for.
    pages = {"/ui/": "dashboard.html", "/ui/apps/": "apps.html", "/ui/pools/": "pools.html",
             "/ui/nodes/": "nodes.html", "/ui/images/": "images.html", "/ui/node/": "node.html",
             "/ui/admin/": "admin.html"}
    files = ("ui.css", "common.js", "dashboard.js", "apps.js", "pools.js", "nodes.js", "images.js", "node.js",
             "preconfig.js", "admin.js")

    def static_file(name):
        return send_from_directory(os.path.join(app.root_path, "static"), name)

    def page(name):
        resp = static_file(name)
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                   "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return resp

    for url, name in pages.items():
        app.add_url_rule(url, "ui_" + name, lambda name=name: page(name))
    for name in files:
        app.add_url_rule("/ui/" + name, "ui_file_" + name, lambda name=name: static_file(name))

    @app.get("/")
    def index():
        return "K8S Appliance admin backend (placeholder)\n"

    return app
