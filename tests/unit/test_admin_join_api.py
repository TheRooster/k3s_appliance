import base64
import datetime

import pytest
from app import admin_join

KEY = "ssh-ed25519 " + base64.b64encode(b"k" * 51).decode()
BODY = {"token": "t", "hostname": "admin2", "address": "10.10.0.30", "internal_iface": "enp0s2",
        "ssh_host_key": KEY + " comment", "os": "debian 12"}


class Cursor:
    def __init__(self, taken):
        self.taken = taken

    def execute(self, sql):
        pass

    def fetchall(self):
        return [(a,) for a in self.taken]


def test_parse_request_strips_the_key_comment():
    assert admin_join.parse_request(BODY) == ("t", "admin2", "10.10.0.30", "enp0s2", KEY)


@pytest.mark.parametrize("field,value", [
    ("hostname", "Admin_2"), ("internal_iface", "e;th"), ("ssh_host_key", "ssh-rsa AAAA"), ("address", "x"),
    ("os", " "), ("token", ""),
])
def test_parse_request_refuses_bad_fields(field, value):
    with pytest.raises(admin_join.Invalid):
        admin_join.parse_request(dict(BODY, **{field: value}))


def test_next_free_address_skips_taken_addresses():
    assert admin_join.next_free_address(Cursor(["10.10.0.3"]), "10.10.0.0/24") == "10.10.0.4"
    assert admin_join.next_free_address(Cursor(["10.10.0.%d" % n for n in range(3, 33)]), "10.10.0.0/24") is None


def test_os_release(tmp_path):
    path = tmp_path / "os-release"
    path.write_text('ID="rocky"\nVERSION_ID="9.4"\n')
    assert admin_join.os_release(str(path)) == "rocky 9"


class OneAdminDb:
    """Answers the 2 statements of GET /api/admin-nodes/<node> for admin1 of 2 admin nodes."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, args=None):
        if "FROM admin_nodes WHERE node_id" in sql:
            joined = datetime.datetime(2026, 12, 1)
            facts = {"mac": "52:54:00:00:00:01", "cpu_cores": 4, "os": "Debian GNU/Linux 12 (bookworm)",
                     "gpus": [{"slot": "0000:00:02.0", "vendor_id": "1234", "device_id": "1111"}], "bogus": 1}
            row = ("admin1", "admin1", "10.10.0.2", "eth1", 150, KEY, joined, facts, joined, 2)
            self.result = [row] if args == ("admin1",) else []
        else:
            started = datetime.datetime(2026, 12, 2)
            self.result = [(3, "remove_admin", "failed", "finished", "etcd refused", "admin", started)]

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


@pytest.fixture
def admin_api(monkeypatch):
    from app import auth, create_app
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(admin_join, "get_db", lambda: OneAdminDb())
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, frozenset({("*", "*", "*")})))
    client = create_app().test_client()
    with client.session_transaction() as s:
        s["user"] = "admin"
    return client


def get(client, path):
    response = client.get(path, headers={"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin"})
    return response.status_code, response.get_json()


def test_the_node_page_gets_an_admin_node_and_its_removals(admin_api):
    status, body = get(admin_api, "/api/admin-nodes/admin1")
    assert status == 200
    assert (body["node"]["internal_iface"], body["node"]["vrrp_priority"], body["last"]) == ("eth1", 150, False)
    hw = body["node"]["hw_facts"]
    assert (body["node"]["mac"], body["node"]["vendor"]) == ("52:54:00:00:00:01", "locally administered, no vendor")
    assert (hw["cpu_cores"], hw["os"]) == (4, "Debian GNU/Linux 12 (bookworm)")
    assert ("bogus" in hw, hw["gpus"][0]["discrete"]) == (False, False)
    assert [(o["op_id"], o["state"], o["message"]) for o in body["ops"]] == [(3, "failed", "etcd refused")]


def test_an_unknown_admin_node_is_404(admin_api):
    assert get(admin_api, "/api/admin-nodes/admin9") == (404, {"error": "unknown admin node"})


def test_admin_hardware_that_fails_the_parser_shows_as_none():
    assert admin_join.hardware({"cpu_cores": 4}) == (None, {}, None)
