"""The internal network's addresses and Kea's lease4 table. Admin nodes take the addresses
ADMIN_FIRST to ADMIN_LAST of the block, and the DHCP pool for workers starts at POOL_FIRST."""
import ipaddress

from flask import request

ADMIN_FIRST, ADMIN_LAST, POOL_FIRST = 3, 32, 33


def leased_mac(db):
    """The MAC that Kea currently leases the client address to, or None."""
    try:
        ip = ipaddress.IPv4Address(request.headers.get("X-Real-IP", ""))
    except ValueError:
        return None
    with db, db.cursor() as cur:
        cur.execute("SELECT encode(hwaddr, 'hex') FROM lease4 WHERE address = %s AND state = 0 "
                    "AND expire > now()", (int(ip),))
        row = cur.fetchone()
    if row is None or len(row[0]) != 12:
        return None
    return ":".join(row[0][i:i + 2] for i in range(0, 12, 2))
