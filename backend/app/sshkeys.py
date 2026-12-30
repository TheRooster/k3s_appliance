"""SSH public keys that may log in as root to a worker that waits for pre-config (feature roadmap 7,
specs/preconfig-ssh-plan.md). The nodes page stores them. A discovery boot fetches them from the internal listener and
starts sshd only while at least one exists. Every /api route needs a session.

The functions above the routes hold the rules and touch no database."""

import base64
import binascii
import hashlib
import re

import psycopg2.errors
from flask import Blueprint, jsonify, request, session

from .db import get_db
from .permissions import requires
from .validate import Invalid

bp = Blueprint("sshkeys", __name__, url_prefix="/api/ssh-keys")

MAX_KEYS = 50
MAX_LINE = 2048
MIN_RSA_BITS = 3072
LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
KEY_TYPES = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
    "ssh-rsa",
)


def _string(blob, at):
    """The length prefixed string of an SSH wire blob at offset at, and the offset after it."""
    if at + 4 > len(blob):
        raise Invalid("the key is cut short")
    size = int.from_bytes(blob[at : at + 4], "big")
    if at + 4 + size > len(blob):
        raise Invalid("the key is cut short")
    return blob[at + 4 : at + 4 + size], at + 4 + size


def parse_key(text):
    """(normalised "type blob", fingerprint) of one public key line, or raise Invalid. The comment of the line is
    dropped. A line with options (command=, from=) fails, because the first word must be a key type."""
    if not isinstance(text, str) or not text.strip():
        raise Invalid("key is required")
    line = text.strip()
    if len(line) > MAX_LINE or "\n" in line or "\r" in line:
        raise Invalid("key must be one line of at most %d characters" % MAX_LINE)
    parts = line.split()
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        raise Invalid("key must start with a key type: %s" % ", ".join(KEY_TYPES))
    key_type = parts[0]
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        raise Invalid("the key data is not base64") from None
    inner, at = _string(blob, 0)
    if inner.decode("ascii", "replace") != key_type:
        raise Invalid("the key data holds a different key type than %s" % key_type)
    if key_type == "ssh-rsa":
        _, at = _string(blob, at)  # the public exponent
        modulus, at = _string(blob, at)
        bits = int.from_bytes(modulus, "big").bit_length()
        if bits < MIN_RSA_BITS:
            raise Invalid("an RSA key must have at least %d bits, this one has %d" % (MIN_RSA_BITS, bits))
    elif key_type == "ssh-ed25519":
        point, at = _string(blob, at)
        if len(point) != 32:
            raise Invalid("an ed25519 key holds 32 bytes")
    if at != len(blob) and key_type in ("ssh-rsa", "ssh-ed25519"):
        raise Invalid("the key has extra data")
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return "%s %s" % (key_type, parts[1]), "SHA256:" + digest


def authorized_keys(rows):
    """The authorized_keys text for rows of (label, public_key). The label is the comment."""
    return "".join("%s %s\n" % (key, label) for label, key in rows)


def _key(row):
    return {
        "label": row[0],
        "fingerprint": row[1],
        "type": row[2].split(" ", 1)[0],
        "created_by": row[3],
        "created_at": row[4].isoformat(),
    }


@bp.get("")
@requires("SSHKey", "read")
def list_keys():
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("SELECT label, fingerprint, public_key, created_by, created_at FROM worker_ssh_keys ORDER BY label")
        return jsonify(keys=[_key(r) for r in cur.fetchall()])


@bp.post("")
@requires("SSHKey", "write")
def add_key():
    body = request.get_json(silent=True)
    try:
        if not isinstance(body, dict):
            raise Invalid("JSON object required")
        label = body.get("label")
        if not isinstance(label, str) or not LABEL.fullmatch(label):
            raise Invalid(
                "label must be 1 to 64 characters of letters, digits and . _ @ -, starting with a letter or digit"
            )
        public_key, fingerprint = parse_key(body.get("key"))
    except Invalid as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    try:
        with db, db.cursor() as cur:
            cur.execute(
                "INSERT INTO worker_ssh_keys (label, public_key, fingerprint, created_by) "
                "SELECT %s, %s, %s, %s WHERE (SELECT count(*) FROM worker_ssh_keys) < %s "
                "RETURNING label, fingerprint, public_key, created_by, created_at",
                (label, public_key, fingerprint, session["user"], MAX_KEYS),
            )
            row = cur.fetchone()
    except psycopg2.errors.UniqueViolation as exc:
        what = "key" if "public_key" in str(exc) else "label"
        return jsonify(error="this %s is stored already" % what), 409
    if row is None:
        return jsonify(error="at most %d keys" % MAX_KEYS), 409
    return jsonify(key=_key(row)), 201


@bp.delete("/<label>")
@requires("SSHKey", "delete")
def delete_key(label):
    db = get_db()
    with db, db.cursor() as cur:
        cur.execute("DELETE FROM worker_ssh_keys WHERE label = %s", (label,))
        if cur.rowcount == 0:
            return jsonify(error="unknown key"), 404
    return "", 204
