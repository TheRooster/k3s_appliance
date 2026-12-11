import ipaddress

import pytest

from app import nodes


def mount(point="/data", disk="sda"):
    return {"disk": disk, "mountpoint": point}


def test_parse_pre_config_defaults_to_ext4():
    out = nodes.parse_pre_config({"os": "alpine", "mounts": [mount()]}, {"sda"})
    assert out == {"os": "alpine", "mounts": [{"disk": "sda", "mountpoint": "/data", "fstype": "ext4"}]}


@pytest.mark.parametrize("mounts", [
    [mount(disk="sdb")],
    [mount("relative")],
    [mount("//data")],
    [mount("/data/../etc")],
    [mount(), mount("/other")],
])
def test_parse_pre_config_refuses_bad_mounts(mounts):
    with pytest.raises(nodes.Invalid):
        nodes.parse_pre_config({"os": "alpine", "mounts": mounts}, {"sda"})


def test_reboot_target_accepts_the_worker_pool():
    assert nodes.reboot_target(int(ipaddress.ip_address("10.10.0.33")), "10.10.0.0/24", 7777) == ("10.10.0.33", 7777)


@pytest.mark.parametrize("address", [None, "x", "10.10.0.32", "10.20.0.40"])
def test_reboot_target_refuses_other_addresses(address):
    with pytest.raises(nodes.Invalid):
        nodes.reboot_target(address, "10.10.0.0/24", 7777)
