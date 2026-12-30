import datetime
import ipaddress

import pytest
from app import nodes


def mount(point="/data", disk="uuid:aa-11"):
    return {"disk": disk, "mountpoint": point}


def test_parse_pre_config_defaults_to_ext4():
    out = nodes.parse_pre_config({"mounts": [mount()]}, {"uuid:aa-11"})
    assert out == {"mounts": [{"disk": "uuid:aa-11", "mountpoint": "/data", "fstype": "ext4"}]}


def test_the_pool_image_decides_the_os_so_pre_config_drops_an_os_key():
    # Clients from before R4 of specs/generic-worker-ops-plan.md still send "os".
    assert nodes.parse_pre_config({"os": "alpine", "mounts": []}, set()) == {"mounts": []}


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
        nodes.parse_pre_config({"mounts": mounts}, {"uuid:aa-11"})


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
    assert nodes.hostname_of(ID, None, {}) == "node-0b7a1c52"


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


def test_parse_pre_config_takes_partitions_volumes_and_arrays():
    ids = {"partuuid:p-1", "lv:vg0-data", "md:48785113c8c535319b6975118a35385a", "uuid:u-2", "serial:S1"}
    mounts = [{"disk": d, "mountpoint": "/m%d" % i} for i, d in enumerate(sorted(ids))]
    assert [m["disk"] for m in nodes.parse_pre_config({"mounts": mounts}, ids)["mounts"]] == sorted(ids)


def test_parse_pre_config_refuses_a_device_that_another_device_uses():
    ids = {"serial:S1", "partuuid:p-1"}
    body = {"mounts": [{"disk": "serial:S1", "mountpoint": "/data"}]}
    with pytest.raises(nodes.Invalid, match="serial:S1 has partitions or is part of another device"):
        nodes.parse_pre_config(body, ids, used={"serial:S1"})
    body["mounts"][0]["disk"] = "partuuid:p-1"
    assert nodes.parse_pre_config(body, ids, used={"serial:S1"})["mounts"][0]["disk"] == "partuuid:p-1"


def test_used_ids_are_the_devices_with_a_partition_table_a_holder_or_a_member_signature():
    hw = {"disks": [{"name": "sda", "serial": "S1", "ptable": True}, {"name": "sda1", "partuuid": "p-1", "held": True},
                    {"name": "sdb", "serial": "S2", "fstype": "linux_raid_member"}, {"name": "sdc", "serial": "S3"},
                    {"name": "sdd", "uuid": "u-4", "fstype": "ext4"}]}
    assert nodes._used_ids(hw) == {"serial:S1", "partuuid:p-1", "serial:S2"}
    assert nodes._used_ids(None) == set()


def row(status, booted, pool_image):
    return (ID, "52:54:00:00:05:01", "kube-1", status, {}, {"mounts": []}, None, None, None, True, None, "kube",
            booted, pool_image, "debian13 version %s" % booted, "debian13 version %s" % pool_image)


@pytest.mark.parametrize("status,booted,pool_image,want", [
    ("active", 1, 2, True), ("active", 2, 2, False), ("active", None, 2, False), ("pre_config", 1, 2, False),
    ("lost", 1, 2, False)])
def test_an_active_node_that_booted_another_version_than_its_pool_needs_a_reboot(status, booted, pool_image, want):
    out = nodes._row(row(status, booted, pool_image))
    assert (out["needs_reboot"], out["boot_image_id"], out["pool_image_id"]) == (want, booted, pool_image)
    assert out["boot_image"] == "debian13 version %s" % booted
    assert out["pool_image"] == "debian13 version %s" % pool_image


def test_every_column_has_a_key():
    assert nodes.KEYS[-4:] == ["boot_image_id", "pool_image_id", "boot_image", "pool_image"]
    assert len(nodes.KEYS) == 16


class OneNodeDb:
    """Answers the 4 statements of GET /api/nodes/<node> for one active node."""

    def __init__(self):
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, args=None):
        self.sql.append(sql)
        if "FROM worker_nodes WHERE node_id" in sql:
            self.result = [row("active", 1, 2)] if args == (ID,) else []
        elif sql.startswith("SELECT name, rules FROM node_pools"):
            self.result = [("kube", {})]
        elif sql.startswith("SELECT labels FROM node_pools"):
            self.result = [({"tier": "web"},)]
        else:
            started = datetime.datetime(2026, 12, 28)
            self.result = [(7, "reboot_worker", "done", "finished", "rebooted", "admin", started)]

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


@pytest.fixture
def node_api(monkeypatch):
    from app import auth, create_app
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    db = OneNodeDb()
    monkeypatch.setattr(nodes, "get_db", lambda: db)
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, frozenset({("*", "*", "*")})))
    client = create_app().test_client()
    with client.session_transaction() as s:
        s["user"] = "admin"
    return client


def get(client, path):
    response = client.get(path, headers={"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin"})
    return response.status_code, response.get_json()


def test_the_node_page_gets_the_row_its_pool_labels_and_its_operations(node_api):
    status, body = get(node_api, "/api/nodes/" + ID)
    assert status == 200
    assert (body["node"]["hostname"], body["node"]["needs_reboot"]) == ("kube-1", True)
    assert body["pool_labels"] == {"tier": "web"}
    assert [(o["op_id"], o["kind"], o["created_by"]) for o in body["ops"]] == [(7, "reboot_worker", "admin")]


@pytest.mark.parametrize("node", ["0b7a1c52-6f0e-4d36-9c0a-5f0f3a0f6a12", "not-a-uuid"])
def test_an_unknown_node_is_404(node_api, node):
    assert get(node_api, "/api/nodes/" + node) == (404, {"error": "unknown node"})
