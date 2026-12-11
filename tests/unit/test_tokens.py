import time

from appliance_common import tokens


def data(**issued):
    return {"tokens": {t: "node-" + t for t in issued}, "issued": dict(issued)}


def test_keep_returns_none_when_nothing_changes():
    assert tokens._keep(data(a=time.time()), lambda t, n: True) is None


def test_keep_drops_rejected_and_expired_tokens():
    now = time.time()
    out = tokens._keep(data(a=now, b=now, old=now - tokens.TOKEN_TTL - 1), lambda t, n: t != "b")
    assert out == {"tokens": {"a": "node-a"}, "issued": {"a": now}}


def test_token_without_issue_time_is_expired():
    assert tokens._keep({"tokens": {"a": "n"}}, lambda t, n: True) == {"tokens": {}, "issued": {}}


def test_consume_succeeds_once(monkeypatch):
    row = [data(a=time.time(), old=0)]

    def update(conn, app, scope, change):
        new = change(row[0])
        row[0] = row[0] if new is None else new

    monkeypatch.setattr(tokens, "update_config_data", update)
    assert tokens.consume(None, "old") is False
    assert tokens.consume(None, "a") is True
    assert tokens.consume(None, "a") is False
