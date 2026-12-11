import pytest

from app import inventory

MAC = "52:54:00:00:03:01"


def test_parse_discovery_normalizes_macs_and_drops_own_mac():
    mac, facts = inventory.parse_discovery(
        {"mac": "52-54-00-00-03-01 ", "other_macs": [MAC.upper(), "52:54:00:00:03:02"], "cpu_cores": 4})
    assert mac == MAC
    assert facts == {"cpu_cores": 4, "other_macs": ["52:54:00:00:03:02"]}


@pytest.mark.parametrize("body", [
    None,
    {},
    {"mac": "nope"},
    {"mac": MAC, "ip": "10.0.0.300"},
    {"mac": MAC, "cpu_cores": True},
    {"mac": MAC, "memory_bytes": -1},
    {"mac": MAC, "disks": [1]},
])
def test_parse_discovery_refuses_bad_input(body):
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery(body)
