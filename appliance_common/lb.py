"""Load balancers for Services of type LoadBalancer (feature roadmap 5, specs/ccm-research.md section 3 to 6).
plan() turns the Services and Nodes of the cluster into the listeners and host routes of haproxy, the ports of
the firewall and a verdict per Service. It reads plain dicts (the JSON of the Kubernetes API) and touches no
database, no network and no clock, so the same input always gives the same output and the same data hash.

A Service is taken as a whole. One bad port refuses the Service and none of its ports is published.

The load balancers share a pool of external addresses that the operator reserved at install time. A port is unique
per address, so 2 Services can use port 5432 on 2 addresses. A Service names its address with the annotation
appliance.io/address (or spec.loadBalancerIP). Without one it gets the first address of the pool where all its
ports are free, and it keeps that address while it exists."""

import ipaddress
import re

# The label that ties a Service to its app. install.sh imports this module before PyYAML may exist, so it
# imports nothing outside the standard library.
APP_KEY = "appliance/app"
POOL_LABEL = "appliance/pool"
WORKER_LABEL = "appliance/node-id"  # only workers carry it
CLASS = "appliance.io/haproxy"
HOSTNAME = "appliance.io/hostname"
TLS = "appliance.io/tls"
PROXY = "appliance.io/proxy-protocol"
ADDRESS = "appliance.io/address"

MIN_PORT, MAX_PORT = 1024, 29999
# Ports that stay out of reach on top of the lists in the iptables data: host routes, the API server, its
# loopback listener and the kubelet. They are bound on every address, so a bind on the VIP fails at reload.
FIXED_RESERVED = frozenset({80, 443, 6443, 6444, 10250})
MAX_LISTENERS_PER_APP = 10
MAX_HOSTS_PER_APP = 20
MAX_LISTENERS = 200
MAX_POOL = 256  # addresses of the pool. Each one is a VRRP address on the external interface.

HOST_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
TLS_MODES = ("none", "terminate", "passthrough")


class Refused(Exception):
    """A Service breaks a rule. reason is the Event reason, the message is for the operator."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason, self.message = reason, message


def reserved_ports(iptables_data):
    """The ports that the appliance holds, from the data dict of every iptables row of config_data.
    Returns {"everywhere": set, "on": {address: set}}. A port is reserved only where the appliance binds it:
    sshd, the API server and the kubelet listen on every address, so their ports are out of reach everywhere.
    The admin UI and haproxy bind the external VIP, so 8080 and 8443 are reserved on that address alone. The ports
    that bind an internal address (etcd, Postgres, nginx) clash with nothing on a pool address."""
    everywhere, on = set(FIXED_RESERVED), {}
    for data in iptables_data:
        everywhere.update(p for p in data.get("external_tcp_ports", []) if isinstance(p, int))
        if data.get("external_vip"):
            on.setdefault(data["external_vip"], set()).update(
                p for p in data.get("external_vip_tcp_ports", []) if isinstance(p, int)
            )
    return {"everywhere": everywhere, "on": on}


def workers(nodes, pool):
    """The backends: workers that are Ready and not cordoned, in the pool (all workers when pool is None).
    A list of {"name", "addr"} sorted by name."""
    out = []
    for node in nodes:
        meta, spec, status = node["metadata"], node.get("spec") or {}, node.get("status") or {}
        labels = meta.get("labels") or {}
        if WORKER_LABEL not in labels or spec.get("unschedulable"):
            continue
        if pool is not None and labels.get(POOL_LABEL) != pool:
            continue
        if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or []):
            continue
        addr = next((a["address"] for a in status.get("addresses") or [] if a.get("type") == "InternalIP"), None)
        if addr:
            out.append({"name": meta["name"], "addr": addr})
    return sorted(out, key=lambda w: w["name"])


def _show(addresses):
    return (
        "%s to %s" % (addresses[0], addresses[-1])
        if len(addresses) > 1
        else (addresses[0] if addresses else "no address")
    )


def validate_pool(cidr, addresses=None, networks=None):
    """The addresses of a pool that the operator reserved, or ValueError. The pool may not hold any of addresses
    ({label: address}, for example the admin VIP) and may not overlap any of networks ({label: cidr}, for example
    the internal network). The whole network counts, so a VIP on its network address is refused too."""
    found = pool_addresses(cidr)
    net = ipaddress.ip_network(cidr)
    for label, value in (addresses or {}).items():
        if ipaddress.ip_address(value) in net:
            raise ValueError("the pool %s holds %s %s. Reserve a range without it." % (cidr, label, value))
    for label, other in (networks or {}).items():
        if net.overlaps(ipaddress.ip_network(other, strict=False)):
            raise ValueError("the pool %s overlaps %s %s." % (cidr, label, other))
    return found


def pool_addresses(cidr, exclude=()):
    """The addresses of the pool as sorted strings: the hosts of the network, minus the addresses in exclude.
    Raises ValueError for text that is not a network, a network of an unsupported size, or an empty pool."""
    net = ipaddress.ip_network(cidr, strict=True)
    if net.version != 4:
        raise ValueError("the pool is an IPv4 network")
    skip = {ipaddress.ip_address(a) for a in exclude}
    found = (
        [str(a) for a in net.hosts() if a not in skip] if net.prefixlen < 31 else [str(a) for a in net if a not in skip]
    )
    if not found:
        raise ValueError("the pool %s holds no address" % cidr)
    if len(found) > MAX_POOL:
        raise ValueError("the pool %s holds %d addresses. The most is %d." % (cidr, len(found), MAX_POOL))
    return found


def _claims(svc, addresses, reserved):
    """The checked wishes of one Service: (dedicated, host, wanted). dedicated is a list of
    (port, node_port, check_port), host is None or a dict, wanted is the address the Service names or None.
    Raises Refused."""
    spec = svc.get("spec") or {}
    notes = svc["metadata"].get("annotations") or {}
    wanted = None
    for value, reason, where in (
        (spec.get("loadBalancerIP"), "LoadBalancerIP", "spec.loadBalancerIP"),
        (notes.get(ADDRESS), "BadAddress", ADDRESS),
    ):
        if value in (None, ""):
            continue
        if value not in addresses:
            raise Refused(reason, "%s is %s. The pool of the appliance holds %s." % (where, value, _show(addresses)))
        if wanted not in (None, value):
            raise Refused("BadAddress", "spec.loadBalancerIP and %s name different addresses" % ADDRESS)
        wanted = value
    if notes.get(PROXY, "") not in ("", "v2"):
        raise Refused("BadAnnotation", "%s is %r. The only value is v2." % (PROXY, notes[PROXY]))
    entries = []
    for p in spec.get("ports") or []:
        if p.get("protocol", "TCP") != "TCP":
            raise Refused(
                "UnsupportedProtocol", "port %s uses %s. haproxy serves TCP only." % (p.get("port"), p.get("protocol"))
            )
        if not p.get("nodePort"):
            raise Refused(
                "NoNodePort", "port %s has no nodePort. Leave allocateLoadBalancerNodePorts on." % p.get("port")
            )
        entries.append(p)
    if not entries:
        raise Refused("NoPorts", "the Service has no port")
    check = spec.get("healthCheckNodePort") if spec.get("externalTrafficPolicy") == "Local" else None

    host = notes.get(HOSTNAME)
    tls = notes.get(TLS, "none")
    if tls not in TLS_MODES:
        raise Refused("BadAnnotation", "%s is %r. Use one of: %s." % (TLS, tls, ", ".join(TLS_MODES)))
    taken = set()
    host_route = None
    if host is not None:
        if len(host) > 253 or not HOST_NAME.match(host):
            raise Refused("BadHostname", "%s is %r. Use a lower case DNS name without wildcard." % (HOSTNAME, host))
        http = next((p for p in entries if p.get("name") == "http"), None) or next(
            (p for p in entries if p["port"] == 80), None
        )
        https = next((p for p in entries if p.get("name") == "https"), None) or next(
            (p for p in entries if p["port"] == 443), None
        )
        if http is None and tls != "passthrough":
            raise Refused("NoHttpPort", "a host route needs a port named http, or port 80")
        if tls == "passthrough" and https is None:
            raise Refused("NoHttpsPort", "passthrough needs a port named https, or port 443")
        host_route = {
            "host": host,
            "tls": tls,
            "http": http and http["nodePort"],
            "https": https and https["nodePort"],
            "check_port": check,
        }
        taken = {id(x) for x in (http, https) if x is not None}
    dedicated = []
    for p in entries:
        if id(p) in taken:
            continue
        port = p["port"]
        if port in reserved["everywhere"] or not MIN_PORT <= port <= MAX_PORT:
            raise Refused(
                "PortReserved",
                "port %d is not available. Use %d to %d, outside the ports the appliance holds."
                % (port, MIN_PORT, MAX_PORT),
            )
        dedicated.append((port, p["nodePort"], check))
    return dedicated, host_route, wanted


def _refusal(app, exc):
    return {"state": "refused", "reason": exc.reason, "message": exc.message, "app": app, "ingress": None}


def plan(services, nodes, apps, addresses, reserved, cert_hosts=(), owners=None, host_routes=True):
    """Everything the controller writes for one pass.

    services: Service objects of type LoadBalancer. nodes: Node objects. apps: {app name: pool or None}.
    addresses: the pool, sorted strings from validate_pool(). reserved: the result of reserved_ports().
    cert_hosts: host names that an uploaded certificate covers. owners: {"addresses": {"namespace/name": address},
    "hosts": {host: "namespace/name"}} from the last pass, so a Service that is published keeps its address and
    its host name against a newer claim. host_routes False refuses a Service with a host name, for a controller whose
    haproxy template has no host routes yet.

    Returns {"services", "lb", "tcp_ports", "rows"}. services maps "namespace/name" to {"state": "active",
    "refused" or "ignored", "reason", "message", "app", "ingress"}. lb is {"listeners", "hosts"} for the data of
    haproxy. tcp_ports is the sorted list of {"address", "port"} for the data of the firewall."""
    owners = owners or {}
    held_addresses, held_hosts = owners.get("addresses", {}), owners.get("hosts", {})
    result, parsed = {}, {}
    for svc in services:
        key = "%s/%s" % (svc["metadata"]["namespace"], svc["metadata"]["name"])
        spec = svc.get("spec") or {}
        if spec.get("type") != "LoadBalancer" or spec.get("loadBalancerClass") not in (None, "", CLASS):
            continue
        app = (svc["metadata"].get("labels") or {}).get(APP_KEY)
        if app not in apps:
            result[key] = {
                "state": "ignored",
                "reason": "NoApp",
                "app": app,
                "ingress": None,
                "message": "the Service has no appliance/app label of a known app. Apply it from an app.",
            }
            continue
        try:
            parsed[key] = (svc, app) + _claims(svc, addresses, reserved)
        except Refused as exc:
            result[key] = _refusal(app, exc)

    # A published Service goes first, then the older one wins. Names break a tie.
    def order(key):
        svc, _app, _dedicated, host, _wanted = parsed[key]
        held = key in held_addresses or bool(host and held_hosts.get(host["host"]) == key)
        return (0 if held else 1, svc["metadata"].get("creationTimestamp", ""), key)

    claimed, claimed_hosts = {}, {}
    used = {"listeners": 0, "per_app": {}, "hosts": {}}
    listeners, hosts, firewall = [], [], set()
    for key in sorted(parsed, key=order):
        svc, app, dedicated, host, wanted = parsed[key]
        pool = apps[app]
        try:
            if host:
                if not host_routes:
                    raise Refused("HostRoutesOff", "host routes are not available yet. Use a port of its own.")
                if claimed_hosts.get(host["host"], key) != key:
                    raise Refused(
                        "HostnameInUse", "host name %s is used by %s" % (host["host"], claimed_hosts[host["host"]])
                    )
                if host["tls"] == "terminate" and host["host"] not in cert_hosts:
                    raise Refused("NoCertificate", "no uploaded certificate covers %s" % host["host"])
                if used["hosts"].get(app, 0) >= MAX_HOSTS_PER_APP:
                    raise Refused("TooManyHosts", "app %s has %d host names already" % (app, MAX_HOSTS_PER_APP))
            if used["per_app"].get(app, 0) + len(dedicated) > MAX_LISTENERS_PER_APP:
                raise Refused("TooManyPorts", "app %s may publish %d ports" % (app, MAX_LISTENERS_PER_APP))
            if used["listeners"] + len(dedicated) > MAX_LISTENERS:
                raise Refused("TooManyPorts", "the appliance publishes %d ports at most" % MAX_LISTENERS)
            sticky = held_addresses.get(key)
            candidates = (
                [wanted]
                if wanted
                else ([sticky] if sticky in addresses else []) + [a for a in addresses if a != sticky]
            )
            if not candidates:
                raise Refused("NoAddress", "the pool holds no address")
            address, blocker = None, None
            for candidate in candidates:
                blocker = None
                for p, _n, _c in dedicated:
                    if p in reserved["on"].get(candidate, ()):
                        blocker = ("PortReserved", p, None)
                        break
                    if (candidate, p) in claimed:
                        blocker = ("PortInUse", p, claimed[(candidate, p)])
                        break
                if blocker is None:
                    address = candidate
                    break
            if address is None:
                reason, port, holder = blocker
                one = wanted or (addresses[0] if len(addresses) == 1 else None)
                where = "on %s" % one if one else "on every address of the pool"
                if reason == "PortReserved":
                    raise Refused(reason, "port %d %s belongs to the appliance" % (port, where))
                raise Refused(reason, "port %d %s is used by %s" % (port, where, holder))
        except Refused as exc:
            result[key] = _refusal(app, exc)
            continue
        used["listeners"] += len(dedicated)
        used["per_app"][app] = used["per_app"].get(app, 0) + len(dedicated)
        servers = workers(nodes, pool)
        proxy = (svc["metadata"].get("annotations") or {}).get(PROXY) == "v2"
        namespace, name = svc["metadata"]["namespace"], svc["metadata"]["name"]
        ports = []
        for port, node_port, check in dedicated:
            claimed[(address, port)] = key
            ports.append(port)
            listeners.append(
                {
                    "id": "%s_%s_%d" % (namespace, name, port),
                    "address": address,
                    "port": port,
                    "check_port": check,
                    "proxy_protocol": proxy,
                    "namespace": namespace,
                    "name": name,
                    "node_port": node_port,
                    "servers": [{"name": s["name"], "addr": s["addr"], "port": node_port} for s in servers],
                }
            )
        if host:
            claimed_hosts[host["host"]] = key
            used["hosts"][app] = used["hosts"].get(app, 0) + 1
            ports += [80] + ([443] if host["tls"] != "none" else [])
            hosts.append(
                {
                    "host": host["host"],
                    "id": "%s_%s" % (namespace, name),
                    "address": address,
                    "tls": host["tls"],
                    "namespace": namespace,
                    "name": name,
                    "app": app,
                    "check_port": host["check_port"],
                    "proxy_protocol": proxy,
                    "http": host["http"]
                    and [{"name": s["name"], "addr": s["addr"], "port": host["http"]} for s in servers],
                    "https": host["https"]
                    and [{"name": s["name"], "addr": s["addr"], "port": host["https"]} for s in servers],
                }
            )
        firewall.update((address, p) for p in ports)
        result[key] = {
            "state": "active",
            "reason": None,
            "message": None,
            "app": app,
            "address": address,
            "ingress": {
                "ip": address,
                "ipMode": "Proxy",
                "ports": [{"port": p, "protocol": "TCP"} for p in sorted(ports)],
            },
        }

    listeners.sort(key=lambda x: x["id"])
    hosts.sort(key=lambda x: x["host"])
    # The data of haproxy holds what the template needs. The columns for the tables stay out of the hash.
    lb = {
        "listeners": [
            {k: x[k] for k in ("id", "address", "port", "check_port", "proxy_protocol", "servers")} for x in listeners
        ],
        "hosts": [
            {k: x[k] for k in ("host", "id", "address", "tls", "check_port", "proxy_protocol", "http", "https")}
            for x in hosts
        ],
    }
    order_ips = {a: i for i, a in enumerate(addresses)}
    tcp_ports = [{"address": a, "port": p} for a, p in sorted(firewall, key=lambda x: (order_ips[x[0]], x[1]))]
    return {"services": result, "lb": lb, "tcp_ports": tcp_ports, "rows": {"listeners": listeners, "hosts": hosts}}
