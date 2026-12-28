"""Kea host reservations of configured workers. Kea reads its hosts table from the shared Postgres on every
request, so a row there gives the worker the same address on every boot, from every admin node's Kea.

A worker is configured once it has a pre-config. Its reservation is the address of its active lease at that time,
the one the operator saw on the node page. The backend writes it when the pre-config is saved, k8s-node-sync fills
the gaps (workers configured before reservations existed, rows that got their lease later), and the deprovision
deletes it with the lease."""

HW_ADDRESS = 0  # Kea's host_identifier_type for a MAC address

# Reserve the newest active lease of each configured worker that has no reservation yet. An address that another
# host holds as a reservation is skipped. %s: one MAC, or NULL for every configured worker.
_RESERVE = """
INSERT INTO hosts (dhcp_identifier, dhcp_identifier_type, dhcp4_subnet_id, ipv4_address)
SELECT DISTINCT ON (l.hwaddr) l.hwaddr, 0, l.subnet_id, l.address
  FROM worker_nodes w
  JOIN lease4 l ON l.hwaddr = decode(replace(w.current_mac::text, ':', ''), 'hex') AND l.state = 0 AND l.expire > now()
 WHERE w.pre_config IS NOT NULL
   AND (%(mac)s::macaddr IS NULL OR w.current_mac = %(mac)s::macaddr)
   AND NOT EXISTS (SELECT 1 FROM hosts h WHERE h.dhcp_identifier = l.hwaddr AND h.dhcp_identifier_type = 0)
   AND NOT EXISTS (SELECT 1 FROM hosts h WHERE h.ipv4_address = l.address AND h.dhcp4_subnet_id = l.subnet_id)
 ORDER BY l.hwaddr, l.expire DESC
ON CONFLICT (dhcp_identifier, dhcp_identifier_type, dhcp4_subnet_id) WHERE dhcp4_subnet_id IS NOT NULL DO NOTHING
RETURNING encode(dhcp_identifier, 'hex'), '0.0.0.0'::inet + ipv4_address
"""


def _mac(hexstr):
    return ":".join(hexstr[i:i + 2] for i in range(0, len(hexstr), 2))


def reserve(cur, mac=None):
    """Reserve the leased address of the configured worker with mac, or of every configured worker without a
    reservation when mac is None. Returns [(mac, address)] of the rows written."""
    cur.execute(_RESERVE, {"mac": mac})
    return [(_mac(h), str(a)) for h, a in cur.fetchall()]


def unreserve(cur, mac):
    """Delete the reservation of mac. Its address goes back to the pool."""
    cur.execute("DELETE FROM hosts WHERE dhcp_identifier = decode(replace(%s, ':', ''), 'hex') "
                "AND dhcp_identifier_type = %s", (mac, HW_ADDRESS))
