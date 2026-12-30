"""Gets and renews the ACME certificate of the admin UI. One run: python3 -m reconciler.acme_renew

A systemd timer starts it every 5 minutes on every admin node, as the account k8s-acme, which may only read the ACME
settings and write the result. It does something only when tls_settings.source is 'acme' and a renewal is asked for
(renew_request above renew_done) or the last run is over RUN_EVERY old. One node at a time runs lego, under a
Postgres advisory lock. lego decides itself whether a certificate is due, so most runs change nothing.

The lego state (account key and certificate files) lives in tls_settings.acme_state as a tar file, so any admin node
can renew with the same ACME account. Needs ACME_DSN. Optional LEGO_BIN (default /usr/local/bin/lego).
"""
import io
import logging
import os
import subprocess
import sys
import tarfile
import tempfile
from datetime import timedelta

import psycopg2

from appliance_common import tls_check
from appliance_common.db import connect

log = logging.getLogger("acme_renew")
LOCK = 7243_0001
RUN_EVERY = timedelta(hours=12)
CERT_NAME = "admin-ui"
TIMEOUT = 900
SETTINGS = ("source, acme_domains, acme_email, acme_server, acme_ca_pem, acme_dns_provider, acme_dns_env, "
            "acme_dns_resolvers, acme_propagation_wait, acme_state, renew_request, renew_done, "
            "acme_last_run IS NULL OR acme_last_run < now() - %s, cert_pem")


def lego_argv(lego, path, s, force):
    """The lego command line for settings s. The credentials are not in it: they go in the environment."""
    # --force-cert-domains renews with the domains of the settings, so a changed list reaches the certificate.
    argv = [lego, "run", "--accept-tos", "--path", path, "--server", s["server"], "--dns", s["provider"],
            "--cert.name", CERT_NAME, "--force-cert-domains", "--log.format", "text"]
    for domain in s["domains"]:
        argv += ["--domains", domain]
    if s["email"]:
        argv += ["--email", s["email"]]
    for resolver in s["resolvers"] or []:
        argv += ["--dns.resolvers", resolver]
    if s["wait"]:
        argv += ["--dns.propagation.wait", "%ds" % s["wait"]]
    if force:
        # An operator asked for it. Scheduled runs keep lego's random sleep of up to 8 minutes, which spreads
        # renewals at the CA.
        argv += ["--renew-force", "--no-random-sleep"]
    return argv


def lego_env(home, dns_env, ca_file):
    """A clean environment: the DNS credentials and nothing of the service's own."""
    env = {k: v for k, v in (dns_env or {}).items()}
    env.update(PATH="/usr/local/bin:/usr/bin:/bin", HOME=home)
    if ca_file:
        env["LEGO_CA_CERTIFICATES"] = ca_file
    return env


def unpack(blob, path):
    if not blob:
        return
    with tarfile.open(fileobj=io.BytesIO(bytes(blob)), mode="r:gz") as tar:
        # Only this service writes the tar. The data filter, where Python has it, refuses links and paths out of path.
        if hasattr(tarfile, "data_filter"):
            tar.extractall(path, filter="data")
        else:
            tar.extractall(path)


def pack(path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(path, arcname=".")
    return buf.getvalue()


def find_certificate(path):
    """(certificate, key) text of lego's certificate files under path, or None."""
    for root, _dirs, files in os.walk(path):
        if CERT_NAME + ".crt" in files and CERT_NAME + ".key" in files:
            with open(os.path.join(root, CERT_NAME + ".crt")) as c, open(os.path.join(root, CERT_NAME + ".key")) as k:
                return c.read(), k.read()
    return None


def run_once(conn, lego):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT " + SETTINGS + " FROM tls_settings WHERE id = 1", (RUN_EVERY,))
        row = cur.fetchone()
    (source, domains, email, server, ca_pem, provider, dns_env, resolvers, wait, state, request, done, stale,
     current) = row
    if source != "acme" or not domains or not provider:
        return "not ACME"
    force = request > done
    if not force and not stale:
        return "not due"
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,))
        if not cur.fetchone()[0]:
            return "another node runs it"
    try:
        s = {"domains": domains, "email": email, "server": server, "provider": provider, "resolvers": resolvers,
             "wait": wait}
        with tempfile.TemporaryDirectory(prefix="acme-") as home:
            path = os.path.join(home, "lego")
            os.makedirs(path)
            unpack(state, path)
            ca_file = None
            if ca_pem:
                ca_file = os.path.join(home, "ca.pem")
                with open(ca_file, "w") as f:
                    f.write(ca_pem)
            try:
                done_run = subprocess.run(lego_argv(lego, path, s, force), env=lego_env(home, dns_env, ca_file),
                                          capture_output=True, text=True, timeout=TIMEOUT, cwd=home)
                out, ok = (done_run.stdout + done_run.stderr).strip(), done_run.returncode == 0
            except (OSError, subprocess.TimeoutExpired) as exc:
                out, ok = "lego did not run: %s" % exc, False
            found = find_certificate(path) if ok else None
            result = "\n".join(out.splitlines()[-12:])[-2000:]
            with conn, conn.cursor() as cur:
                if found and found[0] != current:
                    try:
                        info = tls_check.inspect(found[0], found[1])
                    except tls_check.BadCertificate as exc:
                        ok, result = False, "lego wrote a certificate that cannot serve: %s" % exc
                    else:
                        cur.execute("UPDATE tls_settings SET cert_pem = %s, key_pem = %s, subject = %s, issuer = %s, "
                                    "not_after = %s, domains = %s, updated_at = now() WHERE id = 1",
                                    (found[0], found[1], info["subject"], info["issuer"], info["not_after"],
                                     info["domains"]))
                        result = "new certificate until %s\n%s" % (info["not_after"].strftime("%Y-%m-%d"), result)
                cur.execute("UPDATE tls_settings SET acme_state = %s, acme_last_run = now(), acme_last_ok = %s, "
                            "acme_last_result = %s, renew_done = GREATEST(renew_done, %s) WHERE id = 1",
                            (psycopg2.Binary(pack(path)) if ok else state, ok, result, request))
        return "ok" if ok else "failed"
    finally:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK,))


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    conn = connect(os.environ["ACME_DSN"])
    try:
        outcome = run_once(conn, os.environ.get("LEGO_BIN", "/usr/local/bin/lego"))
    finally:
        conn.close()
    log.info("%s", outcome)
    return 1 if outcome == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
