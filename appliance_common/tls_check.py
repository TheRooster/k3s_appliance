"""Checks of an admin UI certificate and its key, with the openssl command line (it is on every admin node, and the
backend has no crypto library). The backend checks an upload, the renewal service a new ACME certificate, and
k8s-tls-sync every certificate before nginx gets it. The key goes to openssl on stdin, never in an argument."""
import re
import subprocess
from datetime import datetime, timezone

MAX_PEM = 64 * 1024
CERT = re.compile(r"-----BEGIN CERTIFICATE-----\s.*?-----END CERTIFICATE-----", re.S)
KEY = re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----\s.*?-----END (RSA |EC )?PRIVATE KEY-----", re.S)


class BadCertificate(ValueError):
    """The certificate or key cannot serve the admin UI. The message says why."""


def _openssl(args, text):
    try:
        done = subprocess.run(["openssl"] + args, input=text, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BadCertificate("openssl did not run: %s" % exc) from None
    if done.returncode != 0:
        raise BadCertificate(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "openssl failed")
    return done.stdout


def inspect(cert_pem, key_pem=None, now=None):
    """{subject, issuer, not_after, domains} of the first certificate of cert_pem, the one the server presents.
    With key_pem, the key must belong to that certificate. An expired certificate is refused."""
    for name, text, pattern in (("certificate", cert_pem, CERT), ("key", key_pem, KEY)):
        if text is None and name == "key":
            continue
        if not isinstance(text, str) or not pattern.search(text):
            raise BadCertificate("the %s must be PEM text" % name)
        if len(text) > MAX_PEM:
            raise BadCertificate("the %s is over %d KiB" % (name, MAX_PEM // 1024))
    first = CERT.search(cert_pem).group(0) + "\n"
    out = _openssl(["x509", "-noout", "-subject", "-issuer", "-enddate", "-text"], first)
    fields = dict(re.findall(r"^(subject|issuer|notAfter)=[ \t]*(.*)$", out, re.M))
    if "notAfter" not in fields:
        raise BadCertificate("openssl shows no end date for the certificate")
    not_after = datetime.strptime(re.sub(r"\s+", " ", fields["notAfter"]), "%b %d %H:%M:%S %Y %Z")
    not_after = not_after.replace(tzinfo=timezone.utc)
    if not_after <= (now or datetime.now(timezone.utc)):
        raise BadCertificate("the certificate ended on %s" % not_after.strftime("%Y-%m-%d"))
    san = re.search(r"X509v3 Subject Alternative Name:.*?\n\s*(.*)\n", out)
    domains = re.findall(r"DNS:([^,\s]+)", san.group(1)) if san else []
    if key_pem is not None:
        cert_pub = _openssl(["x509", "-noout", "-pubkey"], first)
        # -passin: an encrypted key fails here, without a passphrase prompt.
        key_pub = _openssl(["pkey", "-pubout", "-passin", "pass:"], KEY.search(key_pem).group(0) + "\n")
        if cert_pub.strip() != key_pub.strip():
            raise BadCertificate("the key does not belong to the certificate")
    return {"subject": fields.get("subject", "").strip(), "issuer": fields.get("issuer", "").strip(),
            "not_after": not_after, "domains": domains}
