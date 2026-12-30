import jinja2
import pytest

from appliance_common import pipeline
from reconciler import admin_join

NODES = [("admin1", "10.10.0.2", "enp0s2", 150, "ssh-ed25519 AAA1"),
         ("admin2", "10.10.0.3", "enp0s2", 140, "ssh-ed25519 AAA2")]


def test_render_is_deterministic_and_refuses_missing_keys():
    assert pipeline.render("a={{ a }}\n", {"a": 1}) == "a=1\n"
    with pytest.raises(jinja2.UndefinedError):
        pipeline.render("{{ missing }}", {})


def test_joiner_priority_is_below_every_member():
    assert admin_join.joiner_priority(NODES) == 130
    assert admin_join.joiner_priority([]) == 150
    assert admin_join.joiner_priority([("a", "", "", 5, "")]) == 1


def test_build_inventory_pins_every_remote_host():
    inventory, pins = admin_join.build_inventory(
        "admin1", NODES, joiner=("admin3", "10.10.0.4", "enp0s2", "ssh-ed25519 AAA3"), joiner_prio=130)
    hosts = inventory["all"]["hosts"]
    assert hosts["admin1"]["ansible_connection"] == "local"
    assert hosts["admin3"]["mode"] == "join"
    assert pins == "10.10.0.3 ssh-ed25519 AAA2\n10.10.0.4 ssh-ed25519 AAA3\n"


def test_render_refuses_a_sandbox_escape():
    with pytest.raises(jinja2.exceptions.SecurityError):
        pipeline.render("{{ ''.__class__.__mro__ }}", {})


def test_repository_templates_render_in_the_sandbox():
    # The sandbox must not refuse anything a shipped template does.
    data = {"router_id": "admin1", "curl": "/usr/bin/curl",
            "instances": [{"name": "VI", "interface": "e0", "vrid": 51, "priority": 150, "vip": "10.0.0.1",
                           "prefix": 24, "track_url": "http://127.0.0.1/"}]}
    with open("templates/config/keepalived.j2") as f:
        assert "10.0.0.1/24 dev e0" in pipeline.render(f.read(), data)


def test_a_reseed_keeps_the_keys_of_the_load_balancer_controller():
    from reconciler.seed import keep_controller_keys
    old = {"bind_port": 8080, "lb": {"listeners": [], "hosts": []}, "extra": 1}
    assert keep_controller_keys("haproxy", old, {"bind_port": 8081}) == {"bind_port": 8081, "lb": old["lb"]}
    assert keep_controller_keys("haproxy", None, {"bind_port": 8081}) == {"bind_port": 8081}
    assert keep_controller_keys("haproxy", {"bind_port": 1}, {"bind_port": 8081}) == {"bind_port": 8081}
    ports = [{"address": "10.0.0.5", "port": 9000}]
    kept = keep_controller_keys("iptables", {"lb_tcp_ports": ports, "a": 1}, {"a": 2})
    assert kept == {"a": 2, "lb_tcp_ports": ports}
    assert keep_controller_keys("keepalived", {"lb": 1}, {"a": 2}) == {"a": 2}
    assert keep_controller_keys("haproxy", old, {"lb": "new"}) == {"lb": "new"}


def test_the_keepalived_pool_addresses_follow_the_vip_and_an_empty_pool_changes_nothing():
    base = {"name": "VI_EXTERNAL", "interface": "e1", "vrid": 52, "priority": 150, "vip": "192.0.2.10", "prefix": 24}
    data = {"router_id": "admin1", "curl": "/usr/bin/curl", "instances": [base]}
    with open("templates/config/keepalived.j2") as f:
        template = f.read()
    plain = pipeline.render(template, data)
    assert pipeline.render(template, dict(data, instances=[dict(base, extra_vips=[])])) == plain
    pooled = pipeline.render(template, dict(data, instances=[dict(base, extra_vips=["192.0.2.241", "192.0.2.242"])]))
    assert "    virtual_ipaddress {\n        192.0.2.10/24 dev e1\n        192.0.2.241/24 dev e1\n" \
           "        192.0.2.242/24 dev e1\n    }\n" in pooled
    assert pooled.replace("        192.0.2.241/24 dev e1\n        192.0.2.242/24 dev e1\n", "") == plain


def test_external_adverts_go_out_on_the_internal_interface_and_the_vip_stays_external():
    vi = {"name": "VI_EXTERNAL", "interface": "e0", "vip_interface": "e1", "vrid": 52, "priority": 150,
          "vip": "192.0.2.10", "prefix": 24, "extra_vips": ["192.0.2.241"]}
    with open("templates/config/keepalived.j2") as f:
        text = pipeline.render(f.read(), {"router_id": "admin1", "curl": "/usr/bin/curl", "instances": [vi]})
    assert "    interface e0\n" in text
    assert "192.0.2.10/24 dev e1\n" in text and "192.0.2.241/24 dev e1\n" in text
    assert "    track_interface {\n        e1\n    }\n" in text
    same = pipeline.render(open("templates/config/keepalived.j2").read(),
                           {"router_id": "a", "curl": "c", "instances": [dict(vi, vip_interface="e0")]})
    assert "track_interface" not in same
