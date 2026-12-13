import ipaddress

import pytest

from app import nodes


def mount(point="/data", disk="uuid:aa-11"):
    return {"disk": disk, "mountpoint": point}


def test_parse_pre_config_defaults_to_ext4():
    out = nodes.parse_pre_config({"os": "alpine", "mounts": [mount()]}, {"uuid:aa-11"})
    assert out == {"os": "alpine", "mounts": [{"disk": "uuid:aa-11", "mountpoint": "/data", "fstype": "ext4"}]}


@pytest.mark.parametrize("mounts", [
    [mount(disk="sda")],
    [mount(disk="uuid:other")],
    [mount("relative")],
    [mount("//data")],
    [mount("/data/../etc")],
    [mount(), mount("/other")],
])
def test_parse_pre_config_refuses_bad_mounts(mounts):
    with pytest.raises(nodes.Invalid):
        nodes.parse_pre_config({"os": "alpine", "mounts": mounts}, {"uuid:aa-11"})


def test_reboot_target_accepts_the_worker_pool():
    assert nodes.reboot_target(int(ipaddress.ip_address("10.10.0.33")), "10.10.0.0/24", 7777) == ("10.10.0.33", 7777)


@pytest.mark.parametrize("address", [None, "x", "10.10.0.32", "10.20.0.40"])
def test_reboot_target_refuses_other_addresses(address):
    with pytest.raises(nodes.Invalid):
        nodes.reboot_target(address, "10.10.0.0/24", 7777)


ID = "0b7a1c52-6f0e-4d36-9c0a-5f0f3a0f6a11"


def test_hostname_is_the_label_when_set():
    assert nodes.hostname_of(ID, "kube-3", None) == "kube-3"


def test_hostname_of_a_node_configured_before_hostnames_is_node_and_the_id():
    assert nodes.hostname_of(ID, None, {"os": "alpine"}) == "node-0b7a1c52"


def test_hostname_of_an_unconfigured_node_is_none():
    assert nodes.hostname_of(ID, None, None) is None


@pytest.mark.parametrize("body", [None, {}, {"hostname": None}, {"hostname": ""}])
def test_parse_hostname_empty_means_the_pool_names_the_node(body):
    assert nodes.parse_hostname(body) is None


def test_parse_hostname_accepts_a_dns_label():
    assert nodes.parse_hostname({"hostname": "rack1-node-7"}) == "rack1-node-7"


@pytest.mark.parametrize("typed", ["Upper", "-lead", "trail-", "has space", "dot.ted", "x" * 64, 7, ["a"]])
def test_parse_hostname_refuses_other_names(typed):
    with pytest.raises(nodes.Invalid):
        nodes.parse_hostname({"hostname": typed})


def test_auto_named_recognizes_only_names_of_that_pool():
    assert nodes.auto_named("kube-12", "kube")
    assert not nodes.auto_named("kube-12", "rack")
    assert not nodes.auto_named("kube-x", "kube")
    assert not nodes.auto_named("my-kube-1", "kube")
    assert not nodes.auto_named(None, "kube")


def test_disk_ids_of_the_reported_hardware():
    hw = {"disks": [{"name": "sda", "uuid": "u"}, {"name": "sdb", "serial": "s"}, {"name": "sdc"}]}
    assert nodes._disk_ids(hw) == {"uuid:u", "serial:s"}
    assert nodes._disk_ids(None) == set()
