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


FP = "SHA256:" + "A" * 43


def test_parse_discovery_keeps_the_ssh_facts():
    _, facts = inventory.parse_discovery({"mac": MAC, "ssh": {"state": "ready", "tools": True, "host_key": FP, "x": 1}})
    assert facts["ssh"] == {"state": "ready", "tools": True, "host_key": FP}
    _, facts = inventory.parse_discovery({"mac": MAC, "ssh": {"state": "installing", "tools": False}})
    assert facts["ssh"] == {"state": "installing", "tools": False}
    _, facts = inventory.parse_discovery({"mac": MAC})
    assert "ssh" not in facts


@pytest.mark.parametrize("ssh", [
    "ready", None, {}, {"state": "ready"}, {"tools": True}, {"state": "up", "tools": True},
    {"state": "ready", "tools": "yes"}, {"state": "ready", "tools": True, "host_key": "MD5:aa"},
    {"state": "ready", "tools": True, "host_key": 5}, {"state": "ready", "tools": True, "host_key": FP + "x"},
])
def test_parse_discovery_refuses_bad_ssh_facts(ssh):
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery({"mac": MAC, "ssh": ssh})


def test_parse_discovery_keeps_the_kinds_of_a_partitioned_server():
    disks = [{"name": "sda", "kind": "disk", "size_bytes": 10, "serial": "S1", "ptable": True},
             {"name": "sda1", "kind": "partition", "parent": "sda", "partuuid": "p-1", "uuid": "u-1", "fstype": "ext4"},
             {"name": "dm-0", "kind": "lvm", "lv": "vg0-data", "held": False},
             {"name": "md0", "kind": "raid", "md_uuid": "48785113c8c535319b6975118a35385a"}]
    _, facts = inventory.parse_discovery({"mac": MAC, "disks": disks})
    assert facts["disks"] == disks


@pytest.mark.parametrize("disk", [
    {"name": "sda", "kind": "volume"}, {"name": "sda", "kind": 1}, {"name": "sda1", "parent": "s da"},
    {"name": "sda", "ptable": "yes"}, {"name": "sda", "held": 1}, {"name": "dm-0", "lv": "a b"},
    {"name": "md0", "md_uuid": "x" * 129}, {"name": "sda1", "partuuid": ""}, {"name": "sda1", "fstype": "a;b"},
])
def test_parse_discovery_refuses_bad_device_fields(disk):
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery({"mac": MAC, "disks": [disk]})


def test_parse_discovery_takes_up_to_256_device_entries():
    inventory.parse_discovery({"mac": MAC, "disks": [{"name": "d%d" % i} for i in range(256)]})
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery({"mac": MAC, "disks": [{"name": "d%d" % i} for i in range(257)]})
