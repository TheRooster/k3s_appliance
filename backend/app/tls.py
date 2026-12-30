"""The admin UI certificate (security review finding 5, docs/operations.md). Self-signed by default. An
operator uploads a certificate and key, or sets up ACME with a DNS-01 challenge. k8s-acme-renew gets and renews the
ACME certificate, and k8s-tls-sync installs the chosen one for nginx on every admin node.

The DNS provider credentials go in a column that the backend may write and not read: GET shows their names only.
The functions above the routes hold the rules and touch no database."""
import re

from flask import Blueprint, jsonify, request, session
from psycopg2.extras import Json

from appliance_common import tls_check

from .db import get_db
from .permissions import requires
from .validate import Invalid

bp = Blueprint("tls", __name__, url_prefix="/api/tls")

LETS_ENCRYPT = "https://acme-v02.api.letsencrypt.org/directory"
DOMAIN = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
PROVIDER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
RESOLVER = re.compile(r"^[A-Za-z0-9.:\[\]-]{1,253}:[0-9]{1,5}$")
# lego gets the credentials as its environment. These names change how lego or its libraries run, not which DNS
# account it uses. lego runs as an account that can do nothing but write the certificate, all the same.
ENV_REFUSED = {"PATH", "HOME", "TMPDIR", "SHELL", "USER", "LOGNAME", "SSL_CERT_FILE", "SSL_CERT_DIR", "GODEBUG",
               "GOGC", "GOMAXPROCS", "GOMEMLIMIT", "GOTRACEBACK"}
ENV_PREFIXES_REFUSED = ("LD_", "LEGO_")
# lego reads NAME_FILE as the value of NAME from that file, which would send files of the node to a DNS API. exec runs
# a program that the settings name, and manual waits for a person at a terminal.
PROVIDERS_REFUSED = {"exec", "manual"}
MAX_DOMAINS, MAX_ENV, MAX_VALUE, MAX_RESOLVERS, MAX_WAIT = 10, 20, 4096, 3, 600
COLUMNS = ("source, subject, issuer, not_after, domains, acme_domains, acme_email, acme_server, "
           "acme_ca_pem IS NOT NULL, acme_dns_provider, acme_dns_env_names, acme_dns_resolvers, "
           "acme_propagation_wait, renew_request, renew_done, acme_last_run, acme_last_ok, acme_last_result, "
           "updated_at, updated_by")


def parse_acme(body, have_env):
    """The ACME settings of body as column values, or raise Invalid. env is None when body leaves it out and
    credentials are stored already: the stored ones stay."""
    if not isinstance(body, dict):
        raise Invalid("JSON object required")
    domains = body.get("domains")
    if not isinstance(domains, list) or not 1 <= len(domains) <= MAX_DOMAINS:
        raise Invalid("domains is a list of 1 to %d names" % MAX_DOMAINS)
    for d in domains:
        if not isinstance(d, str) or len(d) > 253 or not DOMAIN.match(d):
            raise Invalid("%r is not a domain name in lower case" % (d,))
    email = body.get("email") or None
    if email is not None and (not isinstance(email, str) or not EMAIL.match(email)):
        raise Invalid("email is an address, or empty")
    server = body.get("server") or LETS_ENCRYPT
    if not isinstance(server, str) or not re.match(r"^https://[^\s]{1,500}$", server):
        raise Invalid("server is the https URL of an ACME directory")
    ca_pem = body.get("ca_pem") or None
    if ca_pem is not None:
        try:
            tls_check.inspect(ca_pem)
        except tls_check.BadCertificate as exc:
            raise Invalid("ca_pem: %s" % exc) from None
    provider = body.get("provider")
    if not isinstance(provider, str) or not PROVIDER.match(provider):
        raise Invalid("provider is the lego name of the DNS provider, such as cloudflare or rfc2136")
    if provider in PROVIDERS_REFUSED:
        raise Invalid("provider %s is refused: it runs a program or waits for a person" % provider)
    env = body.get("env")
    if env is None and not have_env:
        env = {}
    if env is not None:
        if not isinstance(env, dict) or len(env) > MAX_ENV:
            raise Invalid("env is an object of at most %d names and values" % MAX_ENV)
        for name, value in env.items():
            if not ENV_NAME.match(name):
                raise Invalid("%r is not an environment variable name in upper case" % name)
            if name in ENV_REFUSED or name.startswith(ENV_PREFIXES_REFUSED):
                raise Invalid("%s is refused: it changes how lego runs" % name)
            if name.endswith("_FILE"):
                raise Invalid("%s is refused: lego would read the value from a file on the node" % name)
            if not isinstance(value, str) or len(value) > MAX_VALUE or "\0" in value or "\n" in value:
                raise Invalid("the value of %s is one line of at most %d characters" % (name, MAX_VALUE))
    resolvers = body.get("resolvers") or []
    if not isinstance(resolvers, list) or len(resolvers) > MAX_RESOLVERS or \
            not all(isinstance(r, str) and RESOLVER.match(r) for r in resolvers):
        raise Invalid("resolvers is a list of at most %d host:port" % MAX_RESOLVERS)
    wait = body.get("propagation_wait", 0)
    if not isinstance(wait, int) or isinstance(wait, bool) or not 0 <= wait <= MAX_WAIT:
        raise Invalid("propagation_wait is 0 to %d seconds" % MAX_WAIT)
    return {"acme_domains": domains, "acme_email": email, "acme_server": server, "acme_ca_pem": ca_pem,
            "acme_dns_provider": provider, "env": env, "acme_dns_resolvers": resolvers,
            "acme_propagation_wait": wait}


def _view(r):
    return {"source": r[0], "subject": r[1], "issuer": r[2], "not_after": r[3].isoformat() if r[3] else None,
            "domains": r[4] or [],
            "acme": {"domains": r[5] or [], "email": r[6], "server": r[7] or LETS_ENCRYPT, "has_ca": r[8],
                     "provider": r[9], "env_names": r[10] or [], "resolvers": r[11] or [], "propagation_wait": r[12],
                     "pending": r[13] > r[14], "last_run": r[15].isoformat() if r[15] else None,
                     "last_ok": r[16], "last_result": r[17]},
            "updated_at": r[18].isoformat(), "updated_by": r[19]}


def _current(cur):
    cur.execute("SELECT " + COLUMNS + " FROM tls_settings WHERE id = 1")
    return _view(cur.fetchone())


@bp.get("")
@requires("Certificate", "read")
def get_tls():
    db = get_db()
    with db, db.cursor() as cur:
        return jsonify(_current(cur))


@bp.put("/upload")
@requires("Certificate", "write")
def upload_certificate():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="JSON object required"), 400
    cert, key = body.get("certificate"), body.get("key")
    try:
        info = tls_check.inspect(cert, key)
    except tls_check.BadCertificate as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("UPDATE tls_settings SET source = 'upload', cert_pem = %s, key_pem = %s, subject = %s, "
                    "issuer = %s, not_after = %s, domains = %s, updated_at = now(), updated_by = %s WHERE id = 1",
                    (cert, key, info["subject"], info["issuer"], info["not_after"], info["domains"],
                     session["user"]))
        return jsonify(_current(cur))


@bp.put("/acme")
@requires("Certificate", "write")
def set_acme():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT acme_dns_env_names IS NOT NULL FROM tls_settings WHERE id = 1 FOR UPDATE")
        have_env = cur.fetchone()[0]
        try:
            acme = parse_acme(request.get_json(silent=True), have_env)
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
        env = acme.pop("env")
        sets = ", ".join("%s = %%s" % k for k in acme)
        values = list(acme.values())
        if env is not None:
            sets += ", acme_dns_env = %s, acme_dns_env_names = %s"
            values += [Json(env), sorted(env)]
        # A save asks for a new certificate now, with the settings as saved.
        cur.execute("UPDATE tls_settings SET " + sets + ", source = 'acme', renew_request = renew_request + 1, "
                    "updated_at = now(), updated_by = %s WHERE id = 1", values + [session["user"]])
        return jsonify(_current(cur))


@bp.post("/renew")
@requires("Certificate", "write")
def renew():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("UPDATE tls_settings SET renew_request = renew_request + 1, updated_at = now(), updated_by = %s "
                    "WHERE id = 1 AND source = 'acme'", (session["user"],))
        if cur.rowcount == 0:
            return jsonify(error="the certificate does not come from ACME"), 409
        return jsonify(_current(cur)), 202


@bp.put("/self-signed")
@requires("Certificate", "write")
def use_self_signed():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("UPDATE tls_settings SET source = 'self-signed', updated_at = now(), updated_by = %s "
                    "WHERE id = 1", (session["user"],))
        return jsonify(_current(cur))
