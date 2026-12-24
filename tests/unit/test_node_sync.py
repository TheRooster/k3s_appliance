import subprocess

import pytest

from reconciler import node_sync


def answer(monkeypatch, states, default="active"):
    """systemctl is-active prints one line per unit, in the order of the arguments, and exits 3 when one is down."""
    def run(args, **_kwargs):
        out = "".join(states.get(unit, default) + "\n" for unit in args[2:])
        return subprocess.CompletedProcess(args, 3 if states else 0, out, "")
    monkeypatch.setattr(node_sync.subprocess, "run", run)


def test_each_service_gets_the_state_of_its_unit(monkeypatch):
    answer(monkeypatch, {"haproxy": "failed", "nginx-reconciler": "activating"})
    states = node_sync.service_states()
    assert set(states) == set(node_sync.SERVICES)
    assert (states["haproxy"], states["nginx-reconciler"], states["keepalived"]) == ("failed", "activating", "active")


def test_kea_takes_the_unit_name_that_the_node_has(monkeypatch):
    others = {"kea-dhcp4-server": "inactive", "isc-kea-dhcp4-server": "inactive"}
    answer(monkeypatch, others)
    assert node_sync.service_states()["kea"] == "active"
    answer(monkeypatch, dict(others, **{"kea-dhcp4": "failed"}))
    assert node_sync.service_states()["kea"] == "failed"
    answer(monkeypatch, dict(others, **{"kea-dhcp4": "inactive"}))
    assert node_sync.service_states()["kea"] == "inactive"


def test_no_answer_of_systemd_is_an_error_and_not_a_state(monkeypatch):
    monkeypatch.setattr(node_sync.subprocess, "run",
                        lambda args, **_k: subprocess.CompletedProcess(args, 1, "", "Failed to connect to bus"))
    with pytest.raises(ValueError, match="Failed to connect to bus"):
        node_sync.service_states()
