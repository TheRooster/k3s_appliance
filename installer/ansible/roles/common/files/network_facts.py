"""Print the addresses derived from the internal CIDR as JSON (design doc 4.2 layout).

.1 is the internal VIP, .2 to .32 are admin nodes, the DHCP pool runs from .33 to the last host.
"""
import ipaddress
import json
import sys

net = ipaddress.ip_network(sys.argv[1], strict=True)
print(json.dumps({
    "internal_prefix": net.prefixlen,
    "internal_vip": str(net.network_address + 1),
    "admin_block_start": str(net.network_address + 2),
    "admin_block_end": str(net.network_address + 32),
    # The admin block as CIDRs, for the from= option of the appliance SSH key (also join.sh).
    "admin_block_cidrs": ",".join(str(n) for n in ipaddress.summarize_address_range(
        net.network_address + 2, net.network_address + 32)),
    "pool_start": str(net.network_address + 33),
    "pool_end": str(net.broadcast_address - 1),
}))
