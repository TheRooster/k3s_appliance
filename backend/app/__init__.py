"""Flask admin backend. Needs ADMIN_DSN (Postgres on the shared internal address) and SECRET_KEY."""
import os
from datetime import timedelta

import psycopg2
from flask import Flask, jsonify, send_from_directory

from . import admin_join, auth, bootstrap, db, inventory, ipxe, nodes


def create_app():
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ["SECRET_KEY"],
        SESSION_COOKIE_SECURE=True,      # nginx serves the UI over HTTPS only
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=64 * 1024,
        INTERNAL_CIDR=os.environ.get("INTERNAL_CIDR", ""),
        REBOOT_PORT=int(os.environ.get("REBOOT_PORT", "7777")),
        INTERNAL_IP=os.environ.get("INTERNAL_IP", ""),
        IPXE_ROOT=os.environ.get("IPXE_ROOT", "/srv/ipxe"),
        K3S_SERVER_URL=os.environ.get("K3S_SERVER_URL", ""),
        K3S_AGENT_TOKEN=os.environ.get("K3S_AGENT_TOKEN", ""),
        K3S_VERSION=os.environ.get("K3S_VERSION", ""),
        BOOTSTRAP_LIB_DIR=os.environ.get("BOOTSTRAP_LIB_DIR", "/opt/k8s-appliance/bootstrap"),
        NODE_ID_FILE=os.environ.get("NODE_ID_FILE", "/etc/k8s-appliance/node-id"),
        APPLIANCE_SSH_PUBKEY=os.environ.get("APPLIANCE_SSH_PUBKEY", "/etc/k8s-appliance/appliance_ssh_key.pub"),
    )
    app.teardown_appcontext(db.close_db)
    app.register_blueprint(auth.bp)
    app.register_blueprint(inventory.bp)
    app.register_blueprint(nodes.bp)
    app.register_blueprint(bootstrap.bp)
    app.register_blueprint(ipxe.bp)
    app.register_blueprint(admin_join.ui)
    app.register_blueprint(admin_join.node)

    @app.errorhandler(psycopg2.OperationalError)
    def database_down(_exc):
        return jsonify(error="database unavailable"), 503

    @app.get("/ui/")
    def ui():
        resp = send_from_directory(os.path.join(app.root_path, "static"), "ui.html")
        resp.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'"
        return resp

    @app.get("/")
    def index():
        return "K8S Appliance admin backend (placeholder)\n"

    return app
