import copy
import json
import threading

import pytest
from test_lb import ADMIN_VIP, APPS, IPTABLES, NODES, PG, WEB, svc, tcp

from appliance_common import lb
from reconciler import lb_controller as ctl


class FakeKube:
    def __init__(self, services, nodes=NODES, fail=None):
        self.items, self.node_items, self.fail = services, nodes, fail
        self.patches, self.events = [], []

    def services(self):
        if self.fail:
            raise OSError(self.fail)
        return copy.deepcopy(self.items)

    def nodes(self):
        return copy.deepcopy(self.node_items)

    def patch_status(self, namespace, name, ingress):
        self.patches.append((namespace, name, ingress))
        for s in self.items:
            if (s["metadata"]["namespace"], s["metadata"]["name"]) == (namespace, name):
                s["status"] = {"loadBalancer": {"ingress": ingress or []}}

    def event(self, service, kind, reason, message):
        self.events.append((service["metadata"]["name"], kind, reason, message))


class FakeStore:
    """What Store.read returns for the cluster, and a record of what the controller writes."""

    def __init__(self, pool=None, missing=None):
        self.pool = pool
        self.missing = missing or {}
        self.writes = []
        self.rows = {}  # key -> (state, reason, message), as lb_services holds them

    def read(self):
        addresses = lb.pool_addresses(self.pool) if self.pool else [ADMIN_VIP]
        return {
            "apps": APPS,
            "missing": self.missing,
            "scopes": ["admin1", "admin2"],
            "reserved": lb.reserved_ports([IPTABLES]),
            "addresses": addresses,
            "previous": dict(self.rows),
            "owners": {"addresses": {}, "hosts": {}},
        }

    def write(self, result, scopes):
        self.writes.append((result, scopes))
        self.rows = {k: (v["state"], v.get("reason"), v.get("message")) for k, v in result["services"].items()}


def two_ports():
    return svc("shop", "web", [tcp(9000, 31000), tcp(9001, 31001)], externalTrafficPolicy="Cluster")


def test_a_new_service_is_written_patched_and_announced():
    kube, store = FakeKube([copy.deepcopy(WEB)]), FakeStore()
    last = ctl.reconcile(kube, store, None)
    result, scopes = store.writes[0]
    assert scopes == ["admin1", "admin2"]
    assert [x["port"] for x in result["lb"]["listeners"]] == [9000]
    assert result["tcp_ports"] == [{"address": ADMIN_VIP, "port": 9000}]
    assert kube.patches == [
        ("shop", "web", [{"ip": ADMIN_VIP, "ipMode": "Proxy", "ports": [{"port": 9000, "protocol": "TCP"}]}])
    ]
    assert kube.events == [("web", "Normal", "Published", "published on %s, ports 9000" % ADMIN_VIP)]
    assert isinstance(last, str)


def test_an_unchanged_cluster_changes_nothing_on_the_next_pass():
    kube, store = FakeKube([copy.deepcopy(WEB)]), FakeStore()
    last = ctl.reconcile(kube, store, None)
    again = ctl.reconcile(kube, store, last)
    assert again == last
    assert len(store.writes) == 1 and len(kube.patches) == 1 and len(kube.events) == 1


def test_a_changed_port_list_is_written_and_the_status_follows():
    kube, store = FakeKube([copy.deepcopy(WEB)]), FakeStore()
    last = ctl.reconcile(kube, store, None)
    kube.items = [two_ports()]
    kube.items[0]["status"] = {
        "loadBalancer": {"ingress": [{"ip": ADMIN_VIP, "ports": [{"port": 9000, "protocol": "TCP"}]}]}
    }
    ctl.reconcile(kube, store, last)
    assert len(store.writes) == 2
    assert [p["port"] for p in kube.patches[-1][2][0]["ports"]] == [9000, 9001]
    assert len(kube.events) == 1  # the Service was already published, so no second Event


def test_a_refused_service_gets_an_event_and_no_ingress():
    bad = svc("shop", "ssh", [tcp(22, 31022)])
    kube, store = FakeKube([bad]), FakeStore()
    ctl.reconcile(kube, store, None)
    assert kube.patches == []
    assert [(e[1], e[2]) for e in kube.events] == [("Warning", "PortReserved")]
    assert store.writes[0][0]["lb"] == {"listeners": []}


def test_the_ingress_of_a_refused_service_is_removed():
    bad = svc("shop", "ssh", [tcp(22, 31022)])
    bad["status"] = {"loadBalancer": {"ingress": [{"ip": ADMIN_VIP}]}}
    kube = FakeKube([bad])
    ctl.reconcile(kube, FakeStore(), None)
    assert kube.patches == [("shop", "ssh", [])]


def test_a_service_without_an_app_is_recorded_and_left_alone():
    plain = svc("misc", "x", [tcp(9100, 31100)], app=None)
    plain["status"] = {"loadBalancer": {"ingress": [{"ip": "10.9.9.9"}]}}
    kube, store = FakeKube([plain]), FakeStore()
    ctl.reconcile(kube, store, None)
    assert kube.patches == []
    assert store.rows["misc/x"][:2] == ("ignored", "NoApp")
    assert [(e[1], e[2]) for e in kube.events] == [("Warning", "NoApp")]


def test_other_services_and_other_classes_are_not_touched():
    cluster_ip = {"metadata": {"namespace": "x", "name": "c"}, "spec": {"type": "ClusterIP"}}
    other = svc("shop", "other", [tcp(9300, 31300)], loadBalancerClass="example.com/lb")
    kube, store = FakeKube([cluster_ip, other]), FakeStore()
    ctl.reconcile(kube, store, None)
    assert store.rows == {} and kube.patches == [] and kube.events == []


def test_a_deleted_service_leaves_the_data():
    kube, store = FakeKube([copy.deepcopy(WEB)]), FakeStore()
    last = ctl.reconcile(kube, store, None)
    kube.items = []
    ctl.reconcile(kube, store, last)
    result, _scopes = store.writes[-1]
    assert result["services"] == {} and result["lb"]["listeners"] == [] and result["tcp_ports"] == []


def test_an_api_failure_changes_nothing():
    kube, store = FakeKube([copy.deepcopy(WEB)], fail="connection refused"), FakeStore()
    with pytest.raises(OSError):
        ctl.reconcile(kube, store, None)
    assert store.writes == [] and kube.patches == [] and kube.events == []


def test_a_pool_gives_each_service_an_address_of_the_pool():
    kube, store = FakeKube([copy.deepcopy(WEB), copy.deepcopy(PG)]), FakeStore(pool="192.168.105.240/29")
    ctl.reconcile(kube, store, None)
    addresses = {x["address"] for x in store.writes[0][0]["lb"]["listeners"]}
    assert addresses <= set(lb.pool_addresses("192.168.105.240/29")) and ADMIN_VIP not in addresses


# --- the watch stream


def test_a_watch_stream_yields_events_and_a_410_raises_gone():
    lines = [
        json.dumps({"type": "ADDED", "object": {"metadata": {"resourceVersion": "5"}}}).encode(),
        b"",
        json.dumps({"type": "BOOKMARK", "object": {"metadata": {"resourceVersion": "6"}}}).encode(),
    ]
    assert [t for t, _o in ctl.watch_events(lines)] == ["ADDED", "BOOKMARK"]
    gone = [json.dumps({"type": "ERROR", "object": {"code": 410, "message": "too old"}}).encode()]
    with pytest.raises(ctl.Gone):
        list(ctl.watch_events(gone))
    other = [json.dumps({"type": "ERROR", "object": {"code": 500, "message": "boom"}}).encode()]
    with pytest.raises(OSError):
        list(ctl.watch_events(other))


class FakeWatchKube:
    """A cluster whose first watch ends with 410, whose second yields one event, and whose third stops the loop."""

    def __init__(self, stop):
        self.lists, self.watches, self.stop = 0, [], stop

    def get(self, path):
        self.lists += 1
        return {"metadata": {"resourceVersion": str(self.lists)}}

    def watch(self, resource, version):
        self.watches.append(version)
        if len(self.watches) == 1:
            raise ctl.Gone("old")
        if len(self.watches) == 2:
            yield "MODIFIED", {"metadata": {"resourceVersion": "9"}}
            return
        self.stop.set()


def test_the_watcher_lists_again_after_410_and_wakes_the_loop():
    wake, stop = threading.Event(), threading.Event()
    kube = FakeWatchKube(stop)
    ctl.watcher(kube, "services", wake, stop)
    assert kube.lists == 2
    assert kube.watches == ["1", "2", "9"]
    assert wake.is_set()


def test_a_listener_that_a_node_could_not_bind_marks_its_service_and_gets_an_event():
    kube, store = FakeKube([copy.deepcopy(WEB)]), FakeStore(missing={"%s:9000" % ADMIN_VIP: ["admin2"]})
    ctl.reconcile(kube, store, None)
    info = store.writes[0][0]["services"]["shop/web"]
    assert info["state"] == "active" and info["reason"] == "ListenerMissing"
    assert "admin2" in info["message"] and "%s:9000" % ADMIN_VIP in info["message"]
    assert [(e[1], e[2]) for e in kube.events] == [("Warning", "ListenerMissing")]
    assert len(kube.patches) == 1  # the Service stays published


def test_the_mark_goes_when_the_node_binds_the_listener_again():
    kube, store = FakeKube([copy.deepcopy(WEB)]), FakeStore(missing={"%s:9000" % ADMIN_VIP: ["admin2"]})
    last = ctl.reconcile(kube, store, None)
    store.missing = {}
    ctl.reconcile(kube, store, last)
    assert store.writes[-1][0]["services"]["shop/web"]["reason"] is None
    assert [(e[1], e[2]) for e in kube.events] == [("Warning", "ListenerMissing"), ("Normal", "Published")]
