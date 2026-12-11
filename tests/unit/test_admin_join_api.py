import base64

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
