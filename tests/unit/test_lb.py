import copy
import json
import shutil
import subprocess

import jinja2
import pytest

from appliance_common import lb, manifest_rules

POOL = lb.pool_addresses("192.168.105.240/29", exclude=["192.168.105.241"])
A1, A2, A3 = POOL[:3]
VIP = A1
ADMIN_VIP = "192.168.105.250"
IPTABLES = {
    "external_vip": ADMIN_VIP,
    "external_tcp_ports": [22],
    "external_vip_tcp_ports": [8080, 8443],
    "internal_admin_tcp_ports": [2379, 2380, 5432, 8008, 10250, 22],
    "internal_client_tcp_ports": [80, 6443],
}
RESERVED = lb.reserved_ports([IPTABLES])
APPS = {"shop": "kube", "db": "kube", "free": None, "other": "gpu"}


def node(name, addr, pool="kube", ready=True, cordoned=False, worker=True):
    labels = {"appliance/pool": pool}
    if worker:
        labels["appliance/node-id"] = "id-" + name
    return {
        "metadata": {"name": name, "labels": labels},
        "spec": {"unschedulable": cordoned},
        "status": {
            "addresses": [{"type": "InternalIP", "address": addr}, {"type": "Hostname", "address": name}],
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


NODES = [node("kube-2", "10.0.0.41"), node("kube-1", "10.0.0.40")]


def svc(namespace, name, ports, app="shop", created="2026-01-01T00:00:00Z", notes=None, **spec):
    return {
        "metadata": {
            "namespace": namespace,
            "name": name,
            "creationTimestamp": created,
            "labels": {"appliance/app": app} if app else {},
            "annotations": notes or {},
        },
        "spec": dict({"type": "LoadBalancer", "ports": ports}, **spec),
    }


def tcp(port, node_port, name=None):
    return dict({"port": port, "nodePort": node_port, "protocol": "TCP"}, **({"name": name} if name else {}))


WEB = svc("shop", "web", [tcp(9000, 31000)], externalTrafficPolicy="Cluster")
PG = svc(
    "db",
    "pg",
    [tcp(15432, 31432), tcp(19187, 31187)],
    app="db",
    externalTrafficPolicy="Local",
    healthCheckNodePort=32100,
)


def run(services, nodes=NODES, **kw):
    return lb.plan(services, nodes, kw.pop("apps", APPS), kw.pop("addresses", POOL), RESERVED, **kw)


def server(name, addr, port):
    return {"name": name, "addr": addr, "port": port}


def servers(port):
    return [server("kube-1", "10.0.0.40", port), server("kube-2", "10.0.0.41", port)]


def test_the_two_examples_of_the_research():
    out = run([PG, WEB])
    assert out["lb"] == {
        "listeners": [
            {
                "id": "db_pg_15432",
                "port": 15432,
                "check_port": 32100,
                "proxy_protocol": False,
                "address": A1,
                "servers": servers(31432),
            },
            {
                "id": "db_pg_19187",
                "port": 19187,
                "check_port": 32100,
                "proxy_protocol": False,
                "address": A1,
                "servers": servers(31187),
            },
            {
                "id": "shop_web_9000",
                "port": 9000,
                "check_port": None,
                "proxy_protocol": False,
                "address": A1,
                "servers": servers(31000),
            },
        ],
        "hosts": [],
    }
    assert out["tcp_ports"] == [{"address": A1, "port": p} for p in (9000, 15432, 19187)]
    assert out["services"]["shop/web"]["ingress"] == {
        "ip": VIP,
        "ipMode": "Proxy",
        "ports": [{"port": 9000, "protocol": "TCP"}],
    }
    assert [p["port"] for p in out["services"]["db/pg"]["ingress"]["ports"]] == [15432, 19187]


def test_the_same_state_gives_the_same_data():
    first = json.dumps(run([PG, WEB])["lb"])
    assert json.dumps(run([WEB, PG], nodes=list(reversed(NODES)))["lb"]) == first


def test_rows_for_the_tables():
    rows = run([WEB])["rows"]["listeners"][0]
    assert (rows["namespace"], rows["name"], rows["port"], rows["node_port"], rows["check_port"]) == (
        "shop",
        "web",
        9000,
        31000,
        None,
    )


def test_only_ready_uncordoned_workers_of_the_pool_are_backends():
    nodes = [
        node("kube-1", "10.0.0.40"),
        node("kube-2", "10.0.0.41", ready=False),
        node("kube-3", "10.0.0.42", cordoned=True),
        node("gpu-1", "10.0.0.50", pool="gpu"),
        node("admin1", "10.10.0.2", worker=False),
    ]
    assert lb.workers(nodes, "kube") == [{"name": "kube-1", "addr": "10.0.0.40"}]
    assert [w["name"] for w in lb.workers(nodes, None)] == ["gpu-1", "kube-1"]
    assert run([WEB], nodes=nodes)["lb"]["listeners"][0]["servers"] == [server("kube-1", "10.0.0.40", 31000)]


def test_a_pool_without_workers_gives_a_listener_without_servers():
    out = run([WEB], nodes=[])
    assert out["lb"]["listeners"][0]["servers"] == []
    assert out["services"]["shop/web"]["state"] == "active"


def test_an_app_without_pool_uses_every_worker():
    nodes = NODES + [node("gpu-1", "10.0.0.50", pool="gpu")]
    out = run([svc("free", "x", [tcp(9100, 31100)], app="free")], nodes=nodes)
    assert [s["name"] for s in out["lb"]["listeners"][0]["servers"]] == ["gpu-1", "kube-1", "kube-2"]


def test_services_of_other_types_or_classes_are_skipped():
    other = svc("shop", "np", [tcp(9001, 31001)], type="NodePort")
    classed = svc("shop", "cls", [tcp(9002, 31002)], loadBalancerClass="example.com/other")
    mine = svc("shop", "mine", [tcp(9003, 31003)], loadBalancerClass="appliance.io/haproxy")
    out = run([other, classed, mine])
    assert list(out["services"]) == ["shop/mine"]


def test_a_service_of_an_unknown_app_is_ignored():
    for item in (svc("shop", "a", [tcp(9000, 31000)], app=None), svc("shop", "b", [tcp(9001, 31001)], app="nope")):
        out = run([item])
        (state,) = out["services"].values()
        assert state["state"] == "ignored" and state["reason"] == "NoApp"
        assert out["tcp_ports"] == []


@pytest.mark.parametrize(
    "port, reason",
    [
        (22, "PortReserved"),
        (80, "PortReserved"),
        (443, "PortReserved"),
        (6443, "PortReserved"),
        (6444, "PortReserved"),
        (10250, "PortReserved"),
        (1023, "PortReserved"),
        (30000, "PortReserved"),
        (32767, "PortReserved"),
    ],
)
def test_reserved_and_out_of_range_ports_are_refused(port, reason):
    out = run([svc("shop", "web", [tcp(port, 31000)])])
    state = out["services"]["shop/web"]
    assert (state["state"], state["reason"], state["ingress"]) == ("refused", reason, None)
    assert out["lb"]["listeners"] == [] and out["tcp_ports"] == []


def test_ports_of_the_edges_are_accepted():
    assert run([svc("shop", "web", [tcp(1024, 31000), tcp(29999, 31001)])])["tcp_ports"] == [
        {"address": A1, "port": 1024},
        {"address": A1, "port": 29999},
    ]


def test_ports_are_reserved_where_the_appliance_binds_them():
    assert RESERVED["everywhere"] == {22, 80, 443, 6443, 6444, 10250}
    assert RESERVED["on"] == {ADMIN_VIP: {8080, 8443}}
    other = lb.reserved_ports(
        [{"external_vip": "10.1.1.1", "external_vip_tcp_ports": [9000], "external_tcp_ports": [2222]}]
    )
    assert 2222 in other["everywhere"] and other["on"] == {"10.1.1.1": {9000}}
    assert lb.reserved_ports([]) == {"everywhere": {80, 443, 6443, 6444, 10250}, "on": {}}


def test_the_ports_of_the_admin_ui_and_haproxy_are_free_on_a_pool_address():
    out = run([svc("shop", "ui", [tcp(8443, 31000)]), svc("shop", "ha", [tcp(8080, 31001)])])
    assert [s["state"] for s in out["services"].values()] == ["active", "active"]


def test_the_ports_of_internal_services_are_free_on_a_pool_address():
    ports = [tcp(5432, 31000), tcp(2379, 31001), tcp(8008, 31002)]
    assert run([svc("shop", "internal", ports)])["services"]["shop/internal"]["state"] == "active"


@pytest.mark.parametrize("port", [8080, 8443])
def test_the_ports_of_the_admin_ui_and_haproxy_are_reserved_on_the_admin_vip(port):
    state = run([svc("shop", "web", [tcp(port, 31000)])], addresses=[ADMIN_VIP])["services"]["shop/web"]
    assert (state["state"], state["reason"]) == ("refused", "PortReserved")
    assert ADMIN_VIP in state["message"] and "belongs to the appliance" in state["message"]


def test_a_service_goes_to_another_address_when_the_vip_holds_its_port():
    out = run([svc("shop", "web", [tcp(8443, 31000)])], addresses=[ADMIN_VIP, A1])
    assert out["services"]["shop/web"]["address"] == A1
    named = svc("shop", "web", [tcp(8443, 31000)], notes={"appliance.io/address": ADMIN_VIP})
    assert run([named], addresses=[ADMIN_VIP, A1])["services"]["shop/web"]["reason"] == "PortReserved"


def test_the_pool_may_not_hold_the_admin_vip_or_overlap_the_internal_network():
    protected = {"the external VIP": ADMIN_VIP, "the first admin node": "192.168.105.11"}
    assert lb.validate_pool("192.168.105.240/29", protected) == lb.pool_addresses("192.168.105.240/29")
    for cidr in ("192.168.105.248/29", "192.168.105.250/32", "192.168.105.0/24", "192.168.105.8/29"):
        with pytest.raises(ValueError, match="holds"):
            lb.validate_pool(cidr, protected)
    networks = {"the internal network": "10.10.0.0/24"}
    with pytest.raises(ValueError, match="overlaps the internal network 10.10.0.0/24"):
        lb.validate_pool("10.10.0.64/28", networks=networks)
    assert lb.validate_pool("192.168.105.240/29", networks=networks)
    with pytest.raises(ValueError):
        lb.validate_pool("192.168.105.241/29", protected)


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"loadBalancerIP": "1.2.3.4"}, "LoadBalancerIP"),
        ({"ports": []}, "NoPorts"),
        ({"ports": [{"port": 9000, "protocol": "UDP", "nodePort": 31000}]}, "UnsupportedProtocol"),
        ({"ports": [{"port": 9000, "protocol": "SCTP", "nodePort": 31000}]}, "UnsupportedProtocol"),
        ({"ports": [{"port": 9000, "protocol": "TCP"}]}, "NoNodePort"),
    ],
)
def test_service_refusals(change, reason):
    item = copy.deepcopy(WEB)
    item["spec"].update(change)
    state = run([item])["services"]["shop/web"]
    assert (state["state"], state["reason"]) == ("refused", reason)


def test_a_load_balancer_ip_of_the_pool_picks_that_address():
    out = run([svc("shop", "web", [tcp(9000, 31000)], loadBalancerIP=A3)])
    assert out["services"]["shop/web"]["address"] == A3
    assert out["services"]["shop/web"]["ingress"]["ip"] == A3
    assert out["lb"]["listeners"][0]["address"] == A3


def test_one_bad_port_refuses_the_whole_service():
    out = run([svc("shop", "web", [tcp(9000, 31000), tcp(6443, 31001)])])
    assert out["services"]["shop/web"]["reason"] == "PortReserved"
    assert out["lb"]["listeners"] == []


ONE = {"addresses": [A1]}


def test_with_one_address_the_older_service_wins_a_port():
    older = svc("shop", "old", [tcp(9000, 31000)], created="2026-01-01T00:00:00Z")
    newer = svc("db", "new", [tcp(9000, 31001)], app="db", created="2026-02-01T00:00:00Z")
    out = run([newer, older], **ONE)
    assert out["services"]["shop/old"]["state"] == "active"
    assert (out["services"]["db/new"]["state"], out["services"]["db/new"]["reason"]) == ("refused", "PortInUse")
    assert "shop/old" in out["services"]["db/new"]["message"]
    assert [x["id"] for x in out["lb"]["listeners"]] == ["shop_old_9000"]


def test_the_same_port_goes_to_the_next_address_of_the_pool():
    older = svc("shop", "old", [tcp(5432, 31000)], created="2026-01-01T00:00:00Z")
    newer = svc("db", "new", [tcp(5432, 31001)], app="db", created="2026-02-01T00:00:00Z")
    out = run([newer, older])
    assert out["services"]["shop/old"]["address"] == A1
    assert out["services"]["db/new"]["address"] == A2
    assert [(x["address"], x["port"]) for x in out["lb"]["listeners"]] == [(A2, 5432), (A1, 5432)]
    assert out["tcp_ports"] == [{"address": A1, "port": 5432}, {"address": A2, "port": 5432}]


def test_a_service_can_name_its_address_and_is_refused_when_the_port_is_taken_there():
    first = svc("shop", "a", [tcp(5432, 31000)], notes={"appliance.io/address": A2}, created="2026-01-01T00:00:00Z")
    second = svc(
        "db", "b", [tcp(5432, 31001)], app="db", notes={"appliance.io/address": A2}, created="2026-02-01T00:00:00Z"
    )
    out = run([first, second])
    assert out["services"]["shop/a"]["address"] == A2
    state = out["services"]["db/b"]
    assert (state["state"], state["reason"]) == ("refused", "PortInUse")
    assert A2 in state["message"] and "shop/a" in state["message"]


def test_every_address_of_the_pool_can_be_full():
    items = [
        svc("shop", "s%d" % i, [tcp(5432, 31000 + i)], created="2026-01-01T00:00:0%dZ" % i)
        for i in range(len(POOL) + 1)
    ]
    out = run(items)
    assert sorted(s["address"] for s in out["services"].values() if s["state"] == "active") == POOL
    (refused,) = [s for s in out["services"].values() if s["state"] == "refused"]
    assert refused["reason"] == "PortInUse" and "every address" in refused["message"]


@pytest.mark.parametrize(
    "notes, spec, reason",
    [
        ({"appliance.io/address": "10.9.9.9"}, {}, "BadAddress"),
        ({"appliance.io/address": "not an address"}, {}, "BadAddress"),
        ({}, {"loadBalancerIP": "10.9.9.9"}, "LoadBalancerIP"),
        ({"appliance.io/address": A2}, {"loadBalancerIP": A3}, "BadAddress"),
    ],
)
def test_an_address_outside_the_pool_is_refused(notes, spec, reason):
    state = run([svc("shop", "web", [tcp(9000, 31000)], notes=notes, **spec)])["services"]["shop/web"]
    assert (state["state"], state["reason"]) == ("refused", reason)


def test_the_annotation_and_the_load_balancer_ip_may_agree():
    out = run([svc("shop", "web", [tcp(9000, 31000)], notes={"appliance.io/address": A2}, loadBalancerIP=A2)])
    assert out["services"]["shop/web"]["address"] == A2


def test_a_published_service_keeps_its_address():
    first = svc("shop", "a", [tcp(5432, 31000)], created="2026-01-01T00:00:00Z")
    second = svc("db", "b", [tcp(9000, 31001)], app="db", created="2026-02-01T00:00:00Z")
    assert run([first, second])["services"]["db/b"]["address"] == A1
    out = run([first, second], owners={"addresses": {"db/b": A3}})
    assert out["services"]["db/b"]["address"] == A3
    assert out["services"]["shop/a"]["address"] == A1


def test_an_owner_keeps_its_port_against_an_older_claim():
    first = svc("shop", "mine", [tcp(9000, 31000)], created="2026-02-01T00:00:00Z")
    older = svc("db", "late", [tcp(9000, 31001)], app="db", created="2026-01-01T00:00:00Z")
    out = run([older, first], owners={"addresses": {"shop/mine": A1}}, **ONE)
    assert out["services"]["shop/mine"]["state"] == "active"
    assert out["services"]["db/late"]["reason"] == "PortInUse"
    assert run([older, first], **ONE)["services"]["db/late"]["state"] == "active"


def test_a_waiting_service_gets_the_port_when_the_owner_goes():
    older = svc("shop", "old", [tcp(9000, 31000)], created="2026-01-01T00:00:00Z")
    newer = svc("db", "new", [tcp(9000, 31001)], app="db", created="2026-02-01T00:00:00Z")
    owners = {"addresses": {"shop/old": A1}}
    assert run([newer], **ONE)["services"]["db/new"]["state"] == "active"
    assert run([newer, older], owners=owners, **ONE)["services"]["db/new"]["state"] == "refused"
    assert run([newer], owners=owners, **ONE)["services"]["db/new"]["state"] == "active"


def test_an_empty_pool_refuses_every_service():
    state = run([WEB], addresses=[])["services"]["shop/web"]
    assert (state["state"], state["reason"]) == ("refused", "NoAddress")


def test_pool_addresses():
    assert lb.pool_addresses("192.168.105.240/29") == ["192.168.105.%d" % n for n in range(241, 247)]
    assert (
        lb.pool_addresses("192.168.105.240/29", exclude=["192.168.105.241", "192.168.105.246"])[0] == "192.168.105.242"
    )
    assert lb.pool_addresses("192.168.105.10/32") == ["192.168.105.10"]
    assert lb.pool_addresses("192.168.105.10/31") == ["192.168.105.10", "192.168.105.11"]
    assert len(lb.pool_addresses("192.168.105.0/24")) == 254
    for bad in ("192.168.105.241/29", "not a cidr", "10.0.0.0/16", "fd00::/120"):
        with pytest.raises(ValueError):
            lb.pool_addresses(bad)
    with pytest.raises(ValueError, match="no address"):
        lb.pool_addresses("192.168.105.10/32", exclude=["192.168.105.10"])


def host_svc(
    name="site", host="shop.example.com", tls="none", ports=None, app="shop", created="2026-01-01T00:00:00Z", **extra
):
    notes = {"appliance.io/hostname": host}
    if tls:
        notes["appliance.io/tls"] = tls
    return svc(
        "shop",
        name,
        ports or [tcp(80, 31080, "http"), tcp(443, 31443, "https")],
        app=app,
        created=created,
        notes=dict(notes, **extra),
    )


def test_a_host_route_uses_the_http_port_and_publishes_80():
    out = run([host_svc()])
    assert out["lb"]["listeners"] == [] and out["tcp_ports"] == [{"address": A1, "port": 80}]
    (route,) = out["lb"]["hosts"]
    assert (route["host"], route["tls"], route["id"]) == ("shop.example.com", "none", "shop_site")
    assert route["http"] == servers(31080) and route["https"] == servers(31443)
    assert out["services"]["shop/site"]["ingress"]["ports"] == [{"port": 80, "protocol": "TCP"}]


def test_host_routes_find_ports_by_number_when_unnamed():
    out = run([host_svc(ports=[tcp(80, 31080), tcp(443, 31443)])])
    assert out["lb"]["hosts"][0]["http"] == servers(31080)


def test_other_ports_of_a_host_service_stay_dedicated():
    out = run([host_svc(ports=[tcp(80, 31080, "http"), tcp(9100, 31100)])])
    assert [x["port"] for x in out["lb"]["listeners"]] == [9100]
    assert out["lb"]["hosts"][0]["https"] is None


def test_terminate_needs_a_certificate_for_the_host():
    item = host_svc(tls="terminate")
    state = run([item])["services"]["shop/site"]
    assert (state["state"], state["reason"]) == ("refused", "NoCertificate")
    ok = run([item], cert_hosts={"shop.example.com"})
    assert ok["services"]["shop/site"]["ingress"]["ports"] == [
        {"port": 80, "protocol": "TCP"},
        {"port": 443, "protocol": "TCP"},
    ]
    assert ok["lb"]["hosts"][0]["tls"] == "terminate"


def test_passthrough_needs_an_https_port_and_no_http_port():
    out = run([host_svc(tls="passthrough", ports=[tcp(443, 31443, "https")])])
    (route,) = out["lb"]["hosts"]
    assert route["http"] is None and route["https"] == servers(31443)
    state = run([host_svc(tls="passthrough", ports=[tcp(80, 31080, "http")])])["services"]["shop/site"]
    assert state["reason"] == "NoHttpsPort"


def test_a_host_route_without_an_http_port_is_refused():
    state = run([host_svc(ports=[tcp(9100, 31100)])])["services"]["shop/site"]
    assert state["reason"] == "NoHttpPort"


@pytest.mark.parametrize(
    "host",
    [
        "Shop.example.com",
        "*.example.com",
        "-a.example.com",
        "a..example.com",
        "a_b.example.com",
        "shop.example.com\nbind *:22",
        "a b",
        "",
        "x" * 64 + ".com",
    ],
)
def test_bad_host_names_never_reach_the_data(host):
    out = run([host_svc(host=host)])
    assert out["services"]["shop/site"]["reason"] == "BadHostname"
    assert out["lb"]["hosts"] == []


def test_bad_annotation_values_are_refused():
    assert run([host_svc(tls="maybe")])["services"]["shop/site"]["reason"] == "BadAnnotation"
    assert (
        run([svc("shop", "x", [tcp(9000, 31000)], notes={"appliance.io/proxy-protocol": "v1"})])["services"]["shop/x"][
            "reason"
        ]
        == "BadAnnotation"
    )


def test_proxy_protocol_v2_is_carried_to_the_listener():
    out = run([svc("shop", "x", [tcp(9000, 31000)], notes={"appliance.io/proxy-protocol": "v2"})])
    assert out["lb"]["listeners"][0]["proxy_protocol"] is True


def test_a_host_name_belongs_to_one_service():
    older = host_svc(name="a", created="2026-01-01T00:00:00Z")
    newer = host_svc(name="b", app="db", created="2026-02-01T00:00:00Z")
    out = run([newer, older])
    assert out["services"]["shop/a"]["state"] == "active"
    assert out["services"]["shop/b"]["reason"] == "HostnameInUse"
    assert [h["id"] for h in out["lb"]["hosts"]] == ["shop_a"]
    kept = run([newer, older], owners={"hosts": {"shop.example.com": "shop/b"}})
    assert kept["services"]["shop/b"]["state"] == "active"


def test_limits_per_app_and_in_total(monkeypatch):
    many = [svc("shop", "s%d" % i, [tcp(9000 + i, 31000 + i)], created="2026-01-01T00:00:%02dZ" % i) for i in range(12)]
    out = run(many)
    assert sum(1 for s in out["services"].values() if s["state"] == "active") == lb.MAX_LISTENERS_PER_APP
    refused = [s for s in out["services"].values() if s["state"] == "refused"]
    assert len(refused) == 2 and all(s["reason"] == "TooManyPorts" for s in refused)
    hosts = [
        host_svc(name="h%d" % i, host="h%d.example.com" % i, created="2026-01-01T00:%02d:00Z" % i) for i in range(22)
    ]
    out = run(hosts)
    assert len(out["lb"]["hosts"]) == lb.MAX_HOSTS_PER_APP
    assert sum(1 for s in out["services"].values() if s["reason"] == "TooManyHosts") == 2
    monkeypatch.setattr(lb, "MAX_LISTENERS", 2)
    spread = [
        svc("shop", "a", [tcp(9000, 31000)], app="shop"),
        svc("db", "b", [tcp(9001, 31001)], app="db"),
        svc("db", "c", [tcp(9002, 31002)], app="db", created="2026-03-01T00:00:00Z"),
    ]
    assert run(spread)["services"]["db/c"]["reason"] == "TooManyPorts"


# --- the label that ties a Service to its app

SERVICE_YAML = (
    "apiVersion: v1\nkind: Service\nmetadata: {name: web, namespace: shop}\n"
    "spec: {type: LoadBalancer, ports: [{port: 9000}]}\n"
)


def test_render_labels_services_with_the_app():
    import yaml

    out = yaml.safe_load(manifest_rules.render(SERVICE_YAML, None, "shop"))
    assert out["metadata"]["labels"] == {"appliance/app": "shop"}
    assert "labels" not in yaml.safe_load(manifest_rules.render(SERVICE_YAML, None))["metadata"]


def test_render_keeps_other_labels_and_refuses_another_app():
    import yaml

    text = SERVICE_YAML.replace("namespace: shop}", "namespace: shop, labels: {tier: web}}")
    assert yaml.safe_load(manifest_rules.render(text, None, "shop"))["metadata"]["labels"] == {
        "tier": "web",
        "appliance/app": "shop",
    }
    manifest_rules.render(
        SERVICE_YAML.replace("namespace: shop}", "namespace: shop, labels: {appliance/app: shop}}"), None, "shop"
    )
    with pytest.raises(manifest_rules.ManifestError, match="another app"):
        manifest_rules.render(
            SERVICE_YAML.replace("namespace: shop}", "namespace: shop, labels: {appliance/app: db}}"), None, "shop"
        )


def test_render_labels_only_services():
    import yaml

    text = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
    assert "labels" not in yaml.safe_load(manifest_rules.render(text, None, "shop"))["metadata"]


# --- the rendered text, with the template of section 3 of the research

TEMPLATE = """global
    maxconn 100
defaults
    mode http
    timeout connect 5s
    timeout client 30s
    timeout server 30s
{% for l in lb.listeners %}
frontend lb_{{ l.id }}
    mode tcp
    bind {{ l.address }}:{{ l.port }}
    timeout client 1h
    default_backend lb_{{ l.id }}

backend lb_{{ l.id }}
    mode tcp
    balance roundrobin
    timeout server 1h
{% if l.check_port %}
    option httpchk GET /healthz
    default-server check port {{ l.check_port }} inter 2s fall 2 rise 2
{% else %}
    default-server check inter 2s fall 2 rise 2
{% endif %}
{% for s in l.servers %}
    server {{ s.name }} {{ s.addr }}:{{ s.port }}{{ ' send-proxy-v2' if l.proxy_protocol else '' }}
{% endfor %}
{% endfor %}
"""


def test_the_data_renders_into_text_for_haproxy(tmp_path):
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True)
    text = env.from_string(TEMPLATE).render(lb=run([PG, WEB], addresses=["127.0.0.1"])["lb"])
    assert "    bind 127.0.0.1:15432\n" in text and "    server kube-2 10.0.0.41:31187\n" in text
    assert "    default-server check port 32100 inter 2s fall 2 rise 2\n" in text
    assert text.count("frontend lb_") == 3
    if shutil.which("haproxy") is None:
        pytest.skip("haproxy is not installed here. The test cluster runs the same check.")
    path = tmp_path / "haproxy.cfg"
    path.write_text(text)
    done = subprocess.run(["haproxy", "-c", "-f", str(path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_host_route_sits_on_the_address_of_its_service():
    first = host_svc(name="a", host="a.example.com", **{"appliance.io/address": A3})
    second = host_svc(name="b", host="b.example.com", tls="terminate")
    out = run([first, second], cert_hosts={"b.example.com"})
    assert {h["host"]: h["address"] for h in out["lb"]["hosts"]} == {"a.example.com": A3, "b.example.com": A1}
    assert out["tcp_ports"] == [
        {"address": A1, "port": 80},
        {"address": A1, "port": 443},
        {"address": A3, "port": 80},
    ]
    assert out["services"]["shop/a"]["ingress"]["ip"] == A3


# --- the shipped templates, rendered the way the reconcilers render them (no trim_blocks)

HAPROXY_DATA = {"bind_address": "192.0.2.10", "bind_port": 8080, "maxconn": 4096}
IPTABLES_DATA = {
    "internal_cidr": "10.10.0.0/24",
    "internal_iface": "eth1",
    "external_iface": "eth0",
    "admin_range": "10.10.0.2-10.10.0.32",
    "internal_client_udp_ports": [69, 8472],
    "internal_client_tcp_ports": [80, 6443],
    "internal_admin_tcp_ports": [22, 2379, 2380, 5432, 8008, 10250],
    "external_tcp_ports": [22],
    "external_vip": "192.0.2.10",
    "external_vip_tcp_ports": [8080, 8443],
}


def shipped(name, data):
    from appliance_common import pipeline

    with open("templates/config/%s.j2" % name) as f:
        return pipeline.render(f.read(), data)


def golden(name):
    with open("tests/unit/golden/%s" % name) as f:
        return f.read()


def test_haproxy_without_load_balancers_renders_the_old_file_byte_for_byte():
    old = golden("haproxy_no_lb.cfg")
    assert shipped("haproxy", HAPROXY_DATA) == old
    assert shipped("haproxy", dict(HAPROXY_DATA, lb={"listeners": [], "hosts": []})) == old
    assert shipped("haproxy", dict(HAPROXY_DATA, lb_pool="192.0.2.240/29")) == old


def test_iptables_without_load_balancers_renders_the_old_file_byte_for_byte():
    old = golden("iptables_no_lb.rules")
    assert shipped("iptables", IPTABLES_DATA) == old
    assert shipped("iptables", dict(IPTABLES_DATA, lb_tcp_ports=[])) == old


def test_haproxy_renders_a_frontend_and_backend_for_each_listener():
    lb_data = run([PG, WEB], addresses=["192.0.2.241", "192.0.2.242"])["lb"]
    text = shipped("haproxy", dict(HAPROXY_DATA, lb=lb_data))
    assert text.startswith(golden("haproxy_no_lb.cfg").rstrip("\n"))
    assert text.count("\nfrontend lb_") == 3 and text.count("\nbackend lb_") == 3
    assert "    bind 192.0.2.241:15432\n" in text and "    server kube-2 10.0.0.41:31187\n" in text
    assert "\n\n\n" not in text and text.endswith("\n") and not text.endswith("\n\n")
    # 2 blank lines of the old file, then one before the comment and one before the backend of each listener
    assert text.count("\n\n") == 2 + 2 * 3


def test_iptables_opens_each_address_and_port_of_the_load_balancers():
    entries = [{"address": "192.0.2.241", "port": 9000}, {"address": "192.0.2.242", "port": 9000}]
    text = shipped("iptables", dict(IPTABLES_DATA, lb_tcp_ports=entries))
    old = golden("iptables_no_lb.rules")
    rules = "".join("-A APPL-INPUT -i eth0 -d %s -p tcp --dport 9000 -j ACCEPT\n" % e["address"] for e in entries)
    marker = "# Forwarding: internal to external"
    block = "# Load balancers: one address and one port each, written by the load balancer controller.\n" + rules
    assert text == old.replace(marker, block + marker)


def test_host_routes_can_be_switched_off():
    svc_ = host_svc(name="a", host="a.example.com")
    on = run([svc_])["services"]["shop/a"]
    assert on["state"] == "active"
    off = lb.plan([svc_], NODES, APPS, POOL, RESERVED, host_routes=False)
    assert (off["services"]["shop/a"]["state"], off["services"]["shop/a"]["reason"]) == ("refused", "HostRoutesOff")
    assert off["lb"] == {"listeners": [], "hosts": []} and off["tcp_ports"] == []
    assert lb.plan([WEB], NODES, APPS, POOL, RESERVED, host_routes=False)["services"]["shop/web"]["state"] == "active"
