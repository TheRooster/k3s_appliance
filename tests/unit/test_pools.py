import pytest

from app import pools

GIB = 2 ** 30
FACTS = {"arch": "x86_64", "cpu_cores": 8, "memory_bytes": 16 * GIB, "model": "Dell Inc. PowerEdge R640",
         "disks": [{"name": "sda", "size_bytes": 500 * GIB, "rotational": False, "uuid": "u-1"},
                   {"name": "sdb", "size_bytes": 4000 * GIB, "rotational": True, "serial": "S2"}]}
MAC = "00:22:72:aa:bb:01"


def test_labels_accept_plain_and_prefixed_keys():
    assert pools.parse_labels({"rack": "a1", "example.com/role": "db"}) == {"rack": "a1", "example.com/role": "db"}


@pytest.mark.parametrize("labels", [
    {"kubernetes.io/role": "x"}, {"node.kubernetes.io/x": "y"}, {"k3s.io/x": "y"}, {"a.k8s.io/x": "y"},
    {"appliance/pool": "x"}, {"bad key": "x"}, {"-lead": "x"}, {"k": "has space"}, {"k": "x" * 64},
    {"k": 1}, {1: "v"}, ["k"], {str(i): "v" for i in range(21)},
])
def test_labels_refuse_reserved_and_invalid(labels):
    with pytest.raises(pools.Invalid):
        pools.parse_labels(labels)


def test_empty_label_value_is_allowed():
    assert pools.parse_labels({"gpu": ""}) == {"gpu": ""}


def test_rules_accept_every_kind():
    rules = {"arch": "aarch64", "min_cpu_cores": 4, "min_memory_gib": 7.5, "min_disks": 2,
             "mac_prefix": "00:22:72", "vendor_contains": "dell", "model_contains": "r640"}
    assert pools.parse_rules(rules) == rules


@pytest.mark.parametrize("rules", [
    {"arc": "x86_64"}, {"arch": "mips"}, {"min_cpu_cores": 0}, {"min_cpu_cores": True}, {"min_memory_gib": "8"},
    {"mac_prefix": "00:22:7"}, {"mac_prefix": "AA:BB"}, {"vendor_contains": ""}, {"model_contains": "x" * 65}, [],
])
def test_rules_refuse_bad_input(rules):
    with pytest.raises(pools.Invalid):
        pools.parse_rules(rules)


def test_pool_without_rules_never_matches():
    assert not pools.pool_matches({}, MAC, "x", FACTS)


def test_pool_matches_when_every_rule_holds():
    rules = {"arch": "x86_64", "min_cpu_cores": 8, "min_memory_gib": 16, "min_disks": 2, "mac_prefix": "00:22",
             "vendor_contains": "MICRO", "model_contains": "poweredge"}
    assert pools.pool_matches(rules, MAC, "American Micro-Fuel Device Corp.", FACTS)


@pytest.mark.parametrize("rule", [{"arch": "aarch64"}, {"min_cpu_cores": 9}, {"min_memory_gib": 17}, {"min_disks": 3},
                                  {"mac_prefix": "52:54"}, {"vendor_contains": "intel"}, {"model_contains": "hp"}])
def test_pool_does_not_match_when_one_rule_fails(rule):
    assert not pools.pool_matches(rule, MAC, "American Micro-Fuel Device Corp.", FACTS)


def test_node_without_a_model_fails_a_model_rule():
    assert not pools.pool_matches({"model_contains": "qemu"}, MAC, "", {"cpu_cores": 2})


def test_matching_pools_lists_every_fit():
    both = [("a", {"arch": "x86_64"}), ("b", {"min_cpu_cores": 2}), ("c", {"arch": "aarch64"}), ("kube", {})]
    assert pools.matching_pools(both, MAC, "", FACTS) == ["a", "b"]


def test_disk_id_prefers_the_filesystem_uuid():
    assert pools.disk_id({"uuid": "u", "serial": "s", "wwn": "w"}) == "uuid:u"
    assert pools.disk_id({"serial": "s", "wwn": "w"}) == "serial:s"
    assert pools.disk_id({"wwn": "w"}) == "wwn:w"
    assert pools.disk_id({"name": "sda"}) is None


TEMPLATE = [{"mountpoint": "/fast", "fstype": "xfs", "ssd": True, "min_size_gib": 100},
            {"mountpoint": "/bulk", "fstype": "ext4", "ssd": False, "min_size_gib": 1000}]


def test_suggestion_matches_size_and_solid_state():
    assert pools.suggest_mounts(TEMPLATE, FACTS["disks"]) == [
        {"disk": "uuid:u-1", "mountpoint": "/fast", "fstype": "xfs"},
        {"disk": "serial:S2", "mountpoint": "/bulk", "fstype": "ext4"}]


def test_suggestion_uses_a_disk_once_and_leaves_none_for_a_misfit():
    template = [{"mountpoint": "/a", "fstype": "ext4"}, {"mountpoint": "/b", "fstype": "ext4"}]
    out = pools.suggest_mounts(template, [{"name": "sda", "size_bytes": GIB, "serial": "S"}])
    assert out == [{"disk": "serial:S", "mountpoint": "/a", "fstype": "ext4"},
                   {"disk": None, "mountpoint": "/b", "fstype": "ext4"}]


def test_suggestion_skips_a_disk_with_no_identifier_or_unknown_type():
    template = [{"mountpoint": "/a", "fstype": "ext4", "ssd": True}]
    assert pools.suggest_mounts(template, [{"name": "sda", "size_bytes": GIB, "rotational": False}])[0]["disk"] is None
    assert pools.suggest_mounts(template, [{"name": "sda", "size_bytes": GIB, "serial": "S"}])[0]["disk"] is None


def test_mount_template_defaults_and_checks():
    assert pools.parse_mount_template([{"mountpoint": "/data"}]) == [{"mountpoint": "/data", "fstype": "ext4"}]
    for bad in ([{"mountpoint": "data"}], [{"mountpoint": "/a"}, {"mountpoint": "/a"}],
                [{"mountpoint": "/a", "fstype": "ntfs"}], [{"mountpoint": "/a", "ssd": "yes"}],
                [{"mountpoint": "/a", "min_size_gib": 5, "max_size_gib": 4}], [{"mountpoint": "/a", "disk": "x"}]):
        with pytest.raises(pools.Invalid):
            pools.parse_mount_template(bad)


def test_parse_pool_needs_a_dns_label_name_only_when_creating():
    assert pools.parse_pool({"name": "rack-a", "labels": {"rack": "a"}}, creating=True)["name"] == "rack-a"
    assert "name" not in pools.parse_pool({"name": "ignored"}, creating=False)
    for bad in ({}, {"name": "Rack"}, {"name": "a_b"}, {"name": "a" * 64}):
        with pytest.raises(pools.Invalid):
            pools.parse_pool(bad, creating=True)
    with pytest.raises(pools.Invalid):
        pools.parse_pool({"name": "x", "os": "windows"}, creating=True)


# Devices as discover.sh reports them since partitions, volumes and arrays are listed too.
SDA = {"name": "sda", "kind": "disk", "size_bytes": 500 * GIB, "rotational": False, "serial": "S1", "ptable": True}
SDA1 = {"name": "sda1", "kind": "partition", "size_bytes": 100 * GIB, "partuuid": "p-1", "parent": "sda"}
SDA2 = {"name": "sda2", "kind": "partition", "size_bytes": 400 * GIB, "partuuid": "p-2", "uuid": "u-2",
        "fstype": "ext4"}
LV = {"name": "dm-0", "kind": "lvm", "size_bytes": 50 * GIB, "lv": "vg0-data"}
RAID = {"name": "md0", "kind": "raid", "size_bytes": 900 * GIB, "md_uuid": "48785113c8c535319b6975118a35385a"}


def test_every_kind_of_device_has_an_id_that_survives_a_reboot():
    assert pools.disk_id(SDA) == "serial:S1"
    assert pools.disk_id(SDA1) == "partuuid:p-1"
    assert pools.disk_id(SDA2) == "uuid:u-2"  # a filesystem UUID goes first
    assert pools.disk_id(LV) == "lv:vg0-data"
    assert pools.disk_id(RAID) == "md:48785113c8c535319b6975118a35385a"


def test_a_disk_rule_counts_whole_disks_only():
    facts = dict(FACTS, disks=[SDA, SDA1, SDA2, LV, RAID])
    assert pools.pool_matches({"min_disks": 1}, MAC, "", facts)
    assert not pools.pool_matches({"min_disks": 2}, MAC, "", facts)
    # A node from before partitions were reported sends no kind, and each entry is a disk.
    assert pools.pool_matches({"min_disks": 2}, MAC, "", FACTS)


def test_a_used_device_is_not_free():
    assert not pools.is_free(SDA)  # a partition table
    assert not pools.is_free({"name": "vdb1", "held": True})
    for kind in ("linux_raid_member", "LVM2_member", "crypto_LUKS"):
        assert not pools.is_free({"name": "vdb", "fstype": kind})
    assert pools.is_free(SDA1) and pools.is_free({"name": "vdb", "fstype": "ext4", "uuid": "u"})


def test_suggestions_pick_free_whole_disks_and_leave_partitions_and_volumes_to_the_operator():
    template = [{"mountpoint": "/a", "fstype": "ext4"}, {"mountpoint": "/b", "fstype": "ext4"}]
    free = {"name": "sdb", "kind": "disk", "size_bytes": GIB, "serial": "S2"}
    out = pools.suggest_mounts(template, [SDA, SDA1, SDA2, LV, RAID, free])
    assert out == [{"disk": "serial:S2", "mountpoint": "/a", "fstype": "ext4"},
                   {"disk": None, "mountpoint": "/b", "fstype": "ext4"}]
