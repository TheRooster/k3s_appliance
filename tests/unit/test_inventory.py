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


def test_parse_discovery_keeps_the_disk_fields_and_the_model():
    _, facts = inventory.parse_discovery(
        {"mac": MAC, "model": "QEMU Standard PC (i440FX + PIIX, 1996)", "disks": [
            {"name": "sda", "size_bytes": 5, "rotational": False, "uuid": "a1b2-c3", "serial": "S_1",
             "wwn": "naa.5000"}]})
    assert facts["model"] == "QEMU Standard PC (i440FX + PIIX, 1996)"
    assert facts["disks"] == [{"name": "sda", "size_bytes": 5, "rotational": False, "uuid": "a1b2-c3",
                               "serial": "S_1", "wwn": "naa.5000"}]


def test_parse_discovery_drops_unknown_disk_fields():
    _, facts = inventory.parse_discovery({"mac": MAC, "disks": [{"name": "sda", "extra": "x"}]})
    assert facts["disks"] == [{"name": "sda"}]


@pytest.mark.parametrize("disk", [
    {"size_bytes": 1}, {"name": "sda;x"}, {"name": "sda", "rotational": 0}, {"name": "sda", "uuid": "a b"},
    {"name": "sda", "serial": ""}, {"name": "sda", "wwn": "x" * 129}, {"name": "sda", "size_bytes": -1},
])
def test_parse_discovery_refuses_bad_disks(disk):
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery({"mac": MAC, "disks": [disk]})


def test_parse_discovery_refuses_a_bad_model():
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery({"mac": MAC, "model": "line\nbreak"})
