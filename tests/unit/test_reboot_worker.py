"""reboot_worker (specs/generic-worker-ops-plan.md, R5): drain, reboot job, new boot ID, uncordon."""
import json

import pytest

from reconciler.admin_join import k8s, ops
from reconciler.admin_join.errors import OpFailed

NODE = "0b7a1c52-6f0e-4d36-9c0a-5f0f3a0f6a11"


@pytest.fixture
def cluster(monkeypatch):
    """A fake k3s: boot_ids returns the next entry of states, kubectl calls are recorded."""
    calls, states = [], []
    monkeypatch.setattr(ops, "kubectl", lambda *args, **kw: calls.append((args, kw.get("stdin"))) or "")
    monkeypatch.setattr(ops, "drain", lambda name: calls.append((("drain", name), None)))
    monkeypatch.setattr(ops, "boot_ids", lambda node_id: states.pop(0) if len(states) > 1 else states[0])
    monkeypatch.setattr(ops, "set_op", lambda *args, **kw: None)
    monkeypatch.setattr(ops.time, "sleep", lambda s: None)
    return calls, states


def test_the_node_is_drained_rebooted_and_uncordoned_after_a_new_boot(cluster):
    calls, states = cluster
    states += [{"w1": (True, "a")}, {"w1": (False, "a")}, {"w1": (True, "a")}, {"w1": (True, "b")}]
    assert ops.reboot_worker(None, "admin1", 1, NODE, False) == "w1 rebooted and back in service"
    names = [c[0][:2] for c in calls]
    assert names[0] == ("drain", "w1")
    assert names[-1] == ("uncordon", "w1")
    job = json.loads(next(stdin for args, stdin in calls if args[0] == "apply"))
    spec = job["spec"]["template"]["spec"]
    assert spec["nodeName"] == "w1"
    assert spec["containers"][0]["command"][-2:] == ["--", "reboot"]


def test_a_node_that_does_not_come_back_stays_cordoned(cluster, monkeypatch):
    calls, states = cluster
    states += [{"w1": (True, "a")}, {"w1": (False, "a")}]
    clock = iter(range(0, 10 ** 6, 1000))
    monkeypatch.setattr(ops.time, "monotonic", lambda: next(clock))
    with pytest.raises(OpFailed, match="stays cordoned"):
        ops.reboot_worker(None, "admin1", 1, NODE, False)
    assert ("uncordon", "w1") not in [c[0][:2] for c in calls]


@pytest.mark.parametrize("state,message", [({}, "no k3s node"), ({"w1": (False, "a")}, "not Ready")])
def test_a_node_without_a_ready_k3s_node_is_refused_before_any_change(cluster, state, message):
    calls, states = cluster
    states.append(state)
    with pytest.raises(OpFailed, match=message):
        ops.reboot_worker(None, "admin1", 1, NODE, False)
    assert calls == []


def test_the_host_job_runs_the_command_in_the_host_namespaces():
    job = k8s.host_job("appliance-poweroff-x", "w1", "poweroff")
    assert job["metadata"]["labels"] == {"app": "appliance-poweroff"}
    assert job["spec"]["template"]["spec"]["containers"][0]["command"] == [
        "nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "poweroff"]


def test_reboot_worker_is_a_known_operation():
    assert ops.OP_HANDLERS["reboot_worker"] is ops.reboot_worker
