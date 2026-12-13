"""Seed a template and its data through the write path (installer use).
Usage: python3 -m reconciler.seed APP TEMPLATE_FILE [--data JSON_FILE] [--scope SCOPE]
Needs ADMIN_DSN (a role that may write the config tables)."""
import argparse
import json
import os

from appliance_common.db import connect
from appliance_common.pipeline import set_template, set_template_and_data
from reconciler.apps import APPS

# Keys of the data that the load balancer controller writes. A reseed of the installer keeps them,
# or a reinstall would drop every listener until the next pass of the controller.
KEPT_KEYS = {"haproxy": ("lb",), "iptables": ("lb_tcp_ports",)}


def keep_controller_keys(app, old, new):
    """new with the keys of the controller copied from old, the data of the row that is replaced."""
    kept = {k: old[k] for k in KEPT_KEYS.get(app, ()) if k in (old or {}) and k not in new}
    return dict(new, **kept)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("app", choices=sorted(APPS))
    ap.add_argument("template")
    ap.add_argument("--data")
    ap.add_argument("--scope", default="global")
    ap.add_argument("--keep-data", action="store_true", help="skip data when the row exists")
    args = ap.parse_args()
    version = APPS[args.app].version()
    if version is None:
        raise SystemExit("%s is not installed, cannot read its version" % args.app)
    conn = connect(os.environ["ADMIN_DSN"])
    with open(args.template) as f:
        template = f.read()
    if not args.data:
        set_template(conn, args.app, version, template)
    else:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT data FROM config_data WHERE app_name=%s AND scope=%s", (args.app, args.scope))
            row = cur.fetchone()
        if row and args.keep_data:
            set_template(conn, args.app, version, template)
        else:
            with open(args.data) as f:
                data = keep_controller_keys(args.app, row[0] if row else None, json.load(f))
            set_template_and_data(conn, args.app, version, template, args.scope, data)
    print("%s %s seeded" % (args.app, version))


if __name__ == "__main__":
    main()
