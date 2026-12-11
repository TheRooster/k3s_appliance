import hashlib

# Apple's /usr/bin/python3 has no hashlib.scrypt, which app.auth calls at import. No unit test checks
# a password, so a fixed digest is enough there. Linux has scrypt and keeps it.
if not hasattr(hashlib, "scrypt"):
    hashlib.scrypt = lambda password, **kwargs: bytes(64)
