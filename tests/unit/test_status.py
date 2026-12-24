from app import status

MEMBERS = [{"name": "admin1", "role": "replica", "state": "streaming"},
           {"name": "admin2", "role": "leader", "state": "running"}]


def test_database_members_come_from_the_first_node_that_answers(monkeypatch):
    asked = []

    def fetch(ip):
        asked.append(ip)
        if ip == "10.0.0.3":
            raise OSError("refused")
        return MEMBERS
    monkeypatch.setattr(status, "fetch_members", fetch)
    found = status.database_members(["10.0.0.3", "10.0.0.4", "10.0.0.5"])
    assert found["admin2"] == {"role": "leader", "state": "running"}
    assert asked == ["10.0.0.3", "10.0.0.4"]


def test_database_members_is_none_when_no_node_answers_or_the_answer_is_malformed(monkeypatch):
    monkeypatch.setattr(status, "fetch_members", lambda ip: [{"role": "leader"}])
    assert status.database_members(["10.0.0.3"]) is None
    assert status.database_members([]) is None


def test_vip_holders():
    members = {m["name"]: m for m in MEMBERS}
    assert status.vip_holders("admin1", members) == {"external": "admin1", "internal": "admin2"}
    assert status.vip_holders(None, None) == {"external": None, "internal": None}
    assert status.vip_holders("admin1", {"admin1": MEMBERS[0]})["internal"] is None
