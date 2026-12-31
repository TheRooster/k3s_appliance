import os
import subprocess

import pytest

from reconciler import node_sync


def answer(monkeypatch, states, default="active"):
    """systemctl is-active prints one line per unit, in the order of the arguments, and exits 3 when one is down."""
    def run(args, **_kwargs):
        out = "".join(states.get(unit, default) + "\n" for unit in args[2:])
        return subprocess.CompletedProcess(args, 3 if states else 0, out, "")
    monkeypatch.setattr(node_sync.subprocess, "run", run)


def test_each_service_gets_the_state_of_its_unit(monkeypatch):
    answer(monkeypatch, {"haproxy": "failed", "nginx-reconciler": "activating"})
    states = node_sync.service_states()
    assert set(states) == set(node_sync.SERVICES)
    assert (states["haproxy"], states["nginx-reconciler"], states["keepalived"]) == ("failed", "activating", "active")


def test_kea_takes_the_unit_name_that_the_node_has(monkeypatch):
    others = {"kea-dhcp4-server": "inactive", "isc-kea-dhcp4-server": "inactive"}
    answer(monkeypatch, others)
    assert node_sync.service_states()["kea"] == "active"
    answer(monkeypatch, dict(others, **{"kea-dhcp4": "failed"}))
    assert node_sync.service_states()["kea"] == "failed"
    answer(monkeypatch, dict(others, **{"kea-dhcp4": "inactive"}))
    assert node_sync.service_states()["kea"] == "inactive"


def test_no_answer_of_systemd_is_an_error_and_not_a_state(monkeypatch):
    monkeypatch.setattr(node_sync.subprocess, "run",
                        lambda args, **_k: subprocess.CompletedProcess(args, 1, "", "Failed to connect to bus"))
    with pytest.raises(ValueError, match="Failed to connect to bus"):
        node_sync.service_states()


def write(root, path, text):
    f = root / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def fake_host(root):
    """An admin node with 1 SSD with 2 partitions, an LVM volume, a GPU, a bridge and a second NIC."""
    write(root, "proc/cpuinfo", "processor\t: 0\ncpu MHz\t\t: 2900.123\nprocessor\t: 1\n")
    write(root, "proc/meminfo", "MemTotal:       16384 kB\n")
    write(root, "sys/class/dmi/id/sys_vendor", "QEMU\n")
    write(root, "sys/class/dmi/id/product_name", 'Standard PC "Q35"\n')
    write(root, "etc/os-release", 'NAME="Debian GNU/Linux"\nPRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\n')
    for nic, mac in (("eth1", "52:54:00:00:00:01"), ("eth0", "52:54:00:00:00:02")):
        write(root, "sys/class/net/%s/address" % nic, mac + "\n")
    write(root, "devices/virtual/net/br0/address", "52:54:00:00:00:03\n")
    write(root, "sys/class/net/tun0/address", "\n")
    (root / "sys/class/net/br0").symlink_to(root / "devices/virtual/net/br0")
    write(root, "sys/block/vda/size", "2097152\n")
    write(root, "sys/block/vda/queue/rotational", "0\n")
    write(root, "sys/block/vda/serial", "SER 123\n")
    (root / "sys/block/vda/holders").mkdir()
    write(root, "sys/block/vda/vda1/size", "2048\n")
    write(root, "sys/block/vda/vda1/partition", "1\n")
    write(root, "sys/block/vda/vda2/size", "4096\n")
    write(root, "sys/block/vda/vda2/partition", "2\n")
    (root / "sys/block/vda/vda2/holders/dm-0").mkdir(parents=True)
    write(root, "sys/block/dm-0/size", "4096\n")
    write(root, "sys/block/dm-0/dm/uuid", "LVM-abc\n")
    write(root, "sys/block/dm-0/dm/name", "vg0-root\n")
    write(root, "sys/block/loop0/size", "8\n")
    write(root, "sys/bus/pci/devices/0000:00:02.0/class", "0x030000\n")
    write(root, "sys/bus/pci/devices/0000:00:02.0/vendor", "0x1234\n")
    write(root, "sys/bus/pci/devices/0000:00:02.0/device", "0x1111\n")
    write(root, "sys/bus/pci/devices/0000:00:03.0/class", "0x020000\n")


BLK = {"vda": {"pttype": "gpt"},
       "vda1": {"uuid": "7A1C-90EE", "fstype": "vfat", "partuuid": "p-1", "mountpoint": "/boot/efi"},
       "vda2": {"fstype": "LVM2_member", "partuuid": "p-2"},
       "dm-0": {"uuid": "u-root", "fstype": "ext4", "mountpoint": "/"}}


def test_admin_hardware_has_the_fields_of_a_discovery_post(tmp_path):
    fake_host(tmp_path)
    facts = node_sync.hardware("eth1", root=str(tmp_path), blk=BLK)
    assert (facts["mac"], facts["cpu_cores"], facts["cpu_mhz"], facts["memory_bytes"]) == ("52:54:00:00:00:01", 2, 2900,
                                                                                            16 * 2 ** 20)
    assert (facts["model"], facts["os"]) == ("QEMU Standard PC Q35", "Debian GNU/Linux 12 (bookworm)")
    assert facts["other_macs"] == ["52:54:00:00:00:02"]
    assert facts["gpus"] == [{"slot": "0000:00:02.0", "vendor_id": "1234", "device_id": "1111"}]
    assert facts["disks"] == [
        {"name": "dm-0", "kind": "lvm", "size_bytes": 4096 * 512, "uuid": "u-root", "fstype": "ext4", "mountpoint": "/",
         "lv": "vg0-root"},
        {"name": "vda", "kind": "disk", "size_bytes": 2097152 * 512, "ptable": True, "rotational": False,
         "serial": "SER_123"},
        {"name": "vda1", "kind": "partition", "size_bytes": 2048 * 512, "uuid": "7A1C-90EE", "fstype": "vfat",
         "partuuid": "p-1", "mountpoint": "/boot/efi", "parent": "vda"},
        {"name": "vda2", "kind": "partition", "size_bytes": 4096 * 512, "fstype": "LVM2_member", "partuuid": "p-2",
         "held": True, "parent": "vda"}]


def test_admin_hardware_passes_the_worker_discovery_parser(tmp_path):
    from app import inventory
    fake_host(tmp_path)
    mac, facts = inventory.parse_discovery(node_sync.hardware("eth1", root=str(tmp_path), blk=BLK))
    assert mac == "52:54:00:00:00:01"
    assert [d["name"] for d in facts["disks"]] == ["dm-0", "vda", "vda1", "vda2"]
    assert facts["disks"][0]["mountpoint"] == "/"


def test_the_backup_report_reads_the_status_file(tmp_path):
    f = tmp_path / "backup-status.json"
    assert node_sync.backup_state(str(f)) == ("none", {})
    f.write_text('{"state": "ok", "at": "2026-12-29T02:41:07Z", "bytes": "5120"}\n')
    assert node_sync.backup_state(str(f)) == ("ok", {"state": "ok", "at": "2026-12-29T02:41:07Z", "bytes": "5120"})
    f.write_text('{"state": "failed", "step": "postgres", "error": "connection refused"}')
    assert node_sync.backup_state(str(f))[0] == "failed"
    f.write_text("not json")
    state, detail = node_sync.backup_state(str(f))
    assert state == "unknown" and detail["error"]
    f.write_text('{"at": "x"}')
    assert node_sync.backup_state(str(f)) == ("unknown", {"error": "no state in the status file"})


class Recorder:
    def __init__(self):
        self.calls = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args):
        self.calls.append(args)


def test_each_service_row_carries_its_detail():
    conn = Recorder()
    node_sync.report_services(conn, "admin1", {"etcd": "active", "backup": "ok"}, 105, {"backup": {"bytes": "9"}})
    assert conn.calls == [("admin1", "etcd", "active", 105, "{}"), ("admin1", "backup", "ok", 105, '{"bytes": "9"}')]


def test_the_disk_report_counts_each_local_filesystem_once(tmp_path, monkeypatch):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/vda1 / ext4 ro,relatime 0 0\n"
        "proc /proc proc rw 0 0\n"
        "tmpfs /run tmpfs rw 0 0\n"
        "/dev/vda1 /tmp ext4 rw 0 0\n"
        "/dev/vda1 /var/lib/kubelet/pods/x ext4 rw 0 0\n"
        "/dev/loop0 /snap/core squashfs ro 0 0\n"
        "/dev/sr0 /media/cd iso9660 ro 0 0\n"
        "/dev/vdb1 /srv/my\\040data xfs rw 0 0\n")
    sizes = {"/": (1000, 150), "/srv/my data": (1000, 600)}
    seen = []

    def statvfs(path):
        seen.append(path)
        blocks, avail = sizes[path]
        return os.statvfs_result((4096, 4096, blocks, avail, avail, 0, 0, 0, 0, 255))

    monkeypatch.setattr(node_sync.os, "statvfs", statvfs)
    state, detail = node_sync.disk_state(str(mounts))
    assert seen == ["/", "/srv/my data"]
    assert state == "low"
    assert detail["mounts"][0] == {"path": "/", "size": 4096000, "avail": 614400, "used_pct": 85.0}
    sizes["/"] = (1000, 50)
    assert node_sync.disk_state(str(mounts))[0] == "full"
    sizes["/"] = (1000, 900)
    assert node_sync.disk_state(str(mounts))[0] == "ok"
    mounts.write_text("tmpfs /run tmpfs rw 0 0\n")
    state, detail = node_sync.disk_state(str(mounts))
    assert state == "unknown" and detail["error"]


def test_the_build_report_reads_the_hash_of_the_last_run(tmp_path):
    f = tmp_path / "build"
    assert node_sync.build_state(str(f)) == ("none", {})
    f.write_text("ab" * 32 + "\n")
    assert node_sync.build_state(str(f)) == ("ok", {"build": "ab" * 32})
    f.write_text("not a hash\n")
    state, detail = node_sync.build_state(str(f))
    assert state == "unknown" and "no build hash" in detail["error"]


POOL = "node-restriction.kubernetes.io/appliance-pool"
ID = "907b9afa-06d5-40ec-b9ad-6fec59630f8b"


def k3s_node(name, **labels):
    return {"metadata": {"name": name, "labels": labels}}


def test_only_the_node_with_the_booted_name_gets_the_pool():
    booted = {ID: ("kube-2", "rack")}
    items = [k3s_node("kube-2", **{"appliance/node-id": ID}),
             k3s_node("rogue", **{"appliance/node-id": ID}),
             k3s_node("admin1")]
    assert node_sync.pool_changes(booted, items) == [("kube-2", "rack")]


def test_a_wrong_or_stray_pool_label_is_corrected_and_a_right_one_kept():
    booted = {ID: ("kube-2", "rack")}
    items = [k3s_node("kube-2", **{"appliance/node-id": ID, POOL: "gpu"}),
             k3s_node("rogue", **{POOL: "rack"}),
             k3s_node("node-x", **{"appliance/node-id": "other", POOL: "rack"})]
    assert node_sync.pool_changes(booted, items) == [("kube-2", "rack"), ("rogue", None), ("node-x", None)]
    items[0]["metadata"]["labels"][POOL] = "rack"
    assert node_sync.pool_changes(booted, items[:1]) == []


def test_a_node_without_labels_is_read():
    assert node_sync.k3s_nodes([{"metadata": {"name": "admin1"}, "status": {}}]) == {}
