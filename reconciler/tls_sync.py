"""Installs the admin UI certificate that tls_settings picks, on this admin node. One process, as root:
python3 -m reconciler.tls_sync

Every TLS_SYNC_INTERVAL seconds (default 30) it reads tls_settings. source 'upload' or 'acme' with a certificate
gives that certificate and key; anything else gives the self-signed files of the installer. When the pair differs
from the files nginx serves, it checks the pair, writes the files, tests the nginx config and reloads nginx. A failed
test puts the old files back. A database outage changes nothing, so nginx keeps the certificate it has.
Needs TLS_SYNC_DSN. Optional TLS_DIR (default /etc/k8s-appliance/tls).
"""
import logging
import os
import shutil
import subprocess
import time

import psycopg2

from appliance_common import tls_check
from appliance_common.db import connect

log = logging.getLogger("tls_sync")
TLS_DIR = os.environ.get("TLS_DIR", "/etc/k8s-appliance/tls")
SELF = ("admin-ui.crt", "admin-ui.key")
ACTIVE = ("admin-ui-active.crt", "admin-ui-active.key")


def read(name):
    try:
        with open(os.path.join(TLS_DIR, name)) as f:
            return f.read()
    except FileNotFoundError:
        return None


def wanted(row):
    """The (certificate, key) text that nginx should serve for the tls_settings row (source, cert, key)."""
    source, cert, key = row
    if source in ("upload", "acme") and cert and key:
        return cert, key, source
    return read(SELF[0]), read(SELF[1]), "self-signed"


def write(name, text, mode):
    path = os.path.join(TLS_DIR, name)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def install(cert, key, run=subprocess.run):
    """Write the pair and reload nginx. Returns None, or the reason the pair stays out."""
    old = (read(ACTIVE[0]), read(ACTIVE[1]))
    write(ACTIVE[0], cert, 0o644)
    write(ACTIVE[1], key, 0o600)
    nginx = shutil.which("nginx") or "/usr/sbin/nginx"
    test = run([nginx, "-t", "-q"], capture_output=True, text=True)
    if test.returncode == 0:
        run(["systemctl", "reload", "nginx"], check=False)
        return None
    if old[0] is not None and old[1] is not None:
        write(ACTIVE[0], old[0], 0o644)
        write(ACTIVE[1], old[1], 0o600)
    return "nginx -t failed: %s" % (test.stderr.strip()[-300:])


def sync(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT source, cert_pem, key_pem FROM tls_settings WHERE id = 1")
        row = cur.fetchone()
    cert, key, source = wanted(row)
    if cert is None or key is None:
        return "no %s certificate on this node" % source
    if (cert, key) == (read(ACTIVE[0]), read(ACTIVE[1])):
        return None
    try:
        info = tls_check.inspect(cert, key)
    except tls_check.BadCertificate as exc:
        return "the %s certificate stays out: %s" % (source, exc)
    problem = install(cert, key)
    if problem:
        return problem
    log.info("installed the %s certificate for %s until %s", source, ", ".join(info["domains"]) or info["subject"],
             info["not_after"].strftime("%Y-%m-%d"))
    return None


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    interval = float(os.environ.get("TLS_SYNC_INTERVAL", "30"))
    conn, last = None, None
    while True:
        try:
            if conn is None or conn.closed:
                conn = connect(os.environ["TLS_SYNC_DSN"])
            problem = sync(conn)
            if problem and problem != last:
                log.warning("%s", problem)
            last = problem
        except psycopg2.Error as exc:
            log.warning("database error, no change: %s", exc)
            conn = None
        except OSError as exc:
            log.warning("file error, no change: %s", exc)
        time.sleep(interval)


if __name__ == "__main__":
    main()
