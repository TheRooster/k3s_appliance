from types import SimpleNamespace

import pytest

from appliance_common.pipeline import digest
from reconciler import daemon, iptables_guard
from reconciler.apps import Iptables

RULES = "*filter\nCOMMIT\n"


class Conn:
    """Answers the three queries of one reconcile pass."""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, args):
        self.row = (digest(RULES),) if "config_rendered" in sql else ({},) if "config_data" in sql else (RULES,)

    def fetchone(self):
        return self.row


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(iptables_guard, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(iptables_guard, "record_kernel", lambda: None)
    monkeypatch.setattr(iptables_guard, "_restore", lambda: SimpleNamespace(returncode=0, stderr=""))
    return tmp_path


def test_rolled_back_first_apply_does_not_load_again(state, monkeypatch):
    spec = Iptables()
    spec.config_path = str(state / "iptables.rules")
    applies = []
    monkeypatch.setattr(spec, "version", lambda: "1")
    monkeypatch.setattr(spec, "validate", lambda path: (True, ""))
    monkeypatch.setattr(spec, "apply", lambda: applies.append(1) or (True, ""))
    monkeypatch.setattr(spec, "drifted", lambda: True)
    guard = SimpleNamespace(probe=lambda: None, confirm=lambda: (False, "rolled back"))
    monkeypatch.setattr(spec, "guard", lambda conn, node: guard)
    monkeypatch.setattr(daemon, "set_status", lambda *a, **kw: None)
    monkeypatch.setattr(daemon, "status_row", lambda *a: None)

    assert daemon.reconcile(Conn(), spec, "admin1") == "error, apply failed"
    assert not (state / "iptables.rules").exists()
    assert daemon.reconcile(Conn(), spec, "admin1") == "skipped, rolled back earlier"
    assert applies == [1]


@pytest.mark.parametrize("previous", ["old rules\n", None])
def test_recover_undoes_an_unfinished_apply(state, previous):
    path = state / "iptables.rules"
    iptables_guard.begin("abc", previous)
    path.write_text("new rules\n")
    iptables_guard.recover(str(path))
    assert (path.read_text() if previous else path.exists()) == (previous or False)
    assert iptables_guard.rejected() == "abc"
    assert iptables_guard._read("pending") is None


def test_recover_leaves_a_finished_apply_alone(state):
    path = state / "iptables.rules"
    iptables_guard.begin("abc", "old rules\n")
    iptables_guard.accept()
    path.write_text("new rules\n")
    iptables_guard.recover(str(path))
    assert path.read_text() == "new rules\n"
