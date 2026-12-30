import pathlib
import subprocess
import types
import uuid

import pytest
from app import bootstrap

LIB = pathlib.Path(__file__).parents[2] / "templates" / "bootstrap"


@pytest.fixture
def ops(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOTSTRAP_DRY_RUN", "1")
    monkeypatch.setenv("BOOTSTRAP_FSTAB", str(tmp_path / "fstab"))
    module = types.ModuleType("worker_ops")
    exec(compile(bootstrap._library(str(LIB)), "worker_ops", "exec"), module.__dict__)  # joined as the backend joins it
    # No udevadm: the device settle step is mdev -s, whatever the test host has.
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    return module


def test_token_matches_what_discover_sh_sends(ops):
    assert ops._token("WD-WX 123\n") == "WD-WX_123"
    assert ops._token("  __a b__ ") == "a_b"


def test_dry_run_finds_a_disk_by_identifier_and_never_by_name(ops, capsys, monkeypatch):
    monkeypatch.setattr(ops.os, "listdir", lambda path: [])      # no /sys/block outside Linux
    ops.write_fstab([{"disk": "uuid:1b4e-28ba", "mountpoint": "/data", "fstype": "ext4"},
                     {"disk": "serial:S2", "mountpoint": "/bulk", "fstype": "xfs"}])
    out = capsys.readouterr().out
    assert "blkid /dev/disk-1b4e-28ba" in out and "blkid /dev/disk-S2" in out
    assert "/dev/sd" not in out


def test_a_bare_device_name_still_works_for_a_mount_saved_before_identifiers(ops):
    assert ops._find_disk("sdb") == "/dev/sdb"


@pytest.mark.parametrize("ident", ["sd b", "uuid:", "bogus:x", "uuid:a;b", ""])
def test_a_bad_identifier_stops_the_script(ops, ident):
    with pytest.raises(SystemExit):
        ops._find_disk(ident)


def ops_done(argv, out):
    return subprocess.CompletedProcess(argv, 0, out, "")


def mount(ops, monkeypatch, text, holders=()):
    """write_fstab for one partition, with blkid answering text. Returns the commands that ran."""
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv)
        return ops_done(argv, text if argv[0] == "blkid" else "")

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_holders", lambda dev: list(holders))
    monkeypatch.setattr(ops, "require_tool", lambda command, package: calls.append(["need", package]))
    ops.write_fstab([{"disk": "partuuid:abc", "mountpoint": "/data", "fstype": "ext4"}])
    return calls


FS = '/dev/vdb1: UUID="1111-2222" BLOCK_SIZE="4096" TYPE="ext4" PARTUUID="p-1"\n'
EMPTY_PART = '/dev/vdb2: PARTUUID="p-2"\n'


def test_an_empty_partition_gets_a_filesystem(ops, monkeypatch):
    # The first blkid shows an empty partition. After mkfs the same call must show a UUID, so the answer changes.
    answers = iter([EMPTY_PART, FS])
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv)
        return ops_done(argv, next(answers) if argv[0] == "blkid" and len(argv) > 1 else "")

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_holders", lambda dev: [])
    monkeypatch.setattr(ops, "require_tool", lambda command, package: calls.append(["need", package]))
    ops.write_fstab([{"disk": "partuuid:p-2", "mountpoint": "/data", "fstype": "ext4"}])
    assert ["need", "e2fsprogs"] in calls and ["mkfs.ext4", "/dev/disk-p-2"] in calls


def test_a_device_with_a_filesystem_is_left_alone(ops, monkeypatch):
    calls = mount(ops, monkeypatch, FS)
    assert not any(c[0].startswith("mkfs") for c in calls)


@pytest.mark.parametrize("info,holders,message", [
    ('/dev/vdb: PTUUID="x" PTTYPE="gpt"\n', [], "has a partition table"),
    ("", ["dm-0"], "is used by dm-0"),
    ('/dev/vdb1: UUID="u" TYPE="LVM2_member" PARTUUID="p"\n', [], "LVM2_member"),
    ('/dev/vdb1: UUID="u" TYPE="linux_raid_member" PARTUUID="p"\n', [], "linux_raid_member"),
    ('/dev/vdb1: UUID="u" TYPE="xfs" PARTUUID="p"\n', [], "holds a xfs filesystem"),
])
def test_a_used_device_is_never_formatted(ops, monkeypatch, info, holders, message):
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv)
        return ops_done(argv, info if argv[0] == "blkid" else "")

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_holders", lambda dev: holders)
    monkeypatch.setattr(ops, "require_tool", lambda command, package: calls.append(["need", package]))
    with pytest.raises(SystemExit, match=message):
        ops.write_fstab([{"disk": "partuuid:abc", "mountpoint": "/data", "fstype": "ext4"}])
    assert not any(c[0].startswith("mkfs") for c in calls)


def test_blkid_fields_do_not_mix_up_uuid_with_partuuid_or_type_with_pttype(ops):
    info = '/dev/vdb1: PARTUUID="p" PTUUID="q" PTTYPE="gpt"\n'
    assert ops._blkid_field(info, "UUID") == "" and ops._blkid_field(info, "TYPE") == ""
    assert ops._blkid_field(info, "PARTUUID") == "p" and ops._blkid_field(info, "PTTYPE") == "gpt"


def test_a_partition_is_found_by_partuuid_and_a_volume_by_its_name(ops, monkeypatch):
    seen = []

    def run(argv, env=None, check=True):
        seen.append(argv)
        return ops_done(argv, "/dev/vdb2\n")

    monkeypatch.setattr(ops, "_run", run)
    assert ops._find_disk("partuuid:p-2") == "/dev/vdb2" and seen == [["findfs", "PARTUUID=p-2"]]
    assert ops._find_disk("uuid:u-1") == "/dev/vdb2" and seen[-1] == ["findfs", "UUID=u-1"]
    monkeypatch.setattr(ops.os.path, "exists", lambda p: p == "/dev/mapper/vg0-data")
    assert ops._find_disk("lv:vg0-data") == "/dev/mapper/vg0-data"
    with pytest.raises(SystemExit):
        monkeypatch.setattr(ops, "DRY", False)
        ops._find_disk("lv:vg0-gone")


def test_a_raid_array_is_found_by_its_uuid_whatever_its_number(ops, monkeypatch, tmp_path):
    arrays = (("md127", "48785113-c8c5-3531-9b69-75118a35385a"), ("md0", "ffffffff-0000-0000-0000-000000000000"))
    for name, value in arrays:
        (tmp_path / name / "md").mkdir(parents=True)
        (tmp_path / name / "md" / "uuid").write_text(value + "\n")
    (tmp_path / "sda").mkdir()
    monkeypatch.setattr(ops, "SYS_BLOCK", str(tmp_path))
    assert ops._find_md("48785113c8c535319b6975118a35385a") == "/dev/md127"
    assert ops._find_md("0" * 32) == ""


def fake_disk(tmp_path, table, sector=512):
    """/sys/class/block and /dev for one disk vda with 2 partitions. The disk image holds the partition table."""
    sysb, dev = tmp_path / "sys", tmp_path / "dev"
    (sysb / "devices" / "vda" / "vda1").mkdir(parents=True)
    (sysb / "devices" / "vda" / "vda2").mkdir()
    (sysb / "devices" / "vda" / "queue").mkdir()
    (sysb / "devices" / "vda" / "queue" / "logical_block_size").write_text("%d\n" % sector)
    (sysb / "devices" / "vda" / "vda1" / "partition").write_text("1\n")
    (sysb / "devices" / "vda" / "vda2" / "partition").write_text("2\n")
    sysb.joinpath("block").mkdir()
    for name in ("vda", "vda1", "vda2"):
        (sysb / "block" / name).symlink_to(sysb / "devices" / "vda" / (name if name != "vda" else ""))
    dev.mkdir()
    (dev / "vda").write_bytes(table)
    return str(sysb / "block"), str(dev)


def gpt(guids, sector=512):
    image = bytearray(sector * 40)
    image[sector:sector + 8] = b"EFI PART"
    image[sector + 72:sector + 80] = (2).to_bytes(8, "little")  # the entries start at LBA 2
    image[sector + 84:sector + 88] = (128).to_bytes(4, "little")
    for i, guid in enumerate(guids):
        entry = 2 * sector + i * 128
        image[entry + 16:entry + 32] = uuid.UUID(guid).bytes_le
    return bytes(image)


GUID1, GUID2 = "79ba884f-06e7-47ea-a4fb-f4a26e764e60", "0263f20c-9062-4ccf-b872-86060c7ed841"


def test_a_partition_is_found_by_the_guid_in_its_gpt_whatever_blkid_prints(ops, monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", fake_disk(tmp_path, gpt([GUID1, GUID2]))[0])
    monkeypatch.setattr(ops, "DEV", str(tmp_path / "dev"))
    monkeypatch.setattr(ops, "_run", lambda argv, env=None, check=True: ops_done(argv, ""))  # findfs finds nothing
    assert ops._partuuid("vda1") == GUID1 and ops._partuuid("vda2") == GUID2
    assert ops._find_disk("partuuid:" + GUID2.upper()) == "/dev/vda2"  # an empty partition, in any letter case
    monkeypatch.setattr(ops, "DRY", False)
    with pytest.raises(SystemExit):
        ops._find_disk("partuuid:ffffffff-0000-0000-0000-000000000000")


def test_a_partition_on_a_4k_disk_is_found(ops, monkeypatch, tmp_path):
    sysb, dev = fake_disk(tmp_path, gpt([GUID1, GUID2], 4096), 4096)
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", sysb)
    monkeypatch.setattr(ops, "DEV", dev)
    assert ops._partuuid("vda2") == GUID2


def test_an_mbr_partition_has_the_disk_signature_and_its_number(ops, monkeypatch, tmp_path):
    image = bytearray(1024)
    image[440:444] = bytes.fromhex("78563412")
    image[510:512] = b"\x55\xaa"
    sysb, dev = fake_disk(tmp_path, bytes(image))
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", sysb)
    monkeypatch.setattr(ops, "DEV", dev)
    monkeypatch.setattr(ops, "_run", lambda argv, env=None, check=True: ops_done(argv, ""))
    assert ops._partuuid("vda2") == "12345678-02"
    assert ops._find_disk("partuuid:12345678-01") == "/dev/vda1"


def test_a_disk_with_no_partition_table_has_no_partuuid(ops, monkeypatch, tmp_path):
    sysb, dev = fake_disk(tmp_path, bytes(2048))
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", sysb)
    monkeypatch.setattr(ops, "DEV", dev)
    assert ops._partuuid("vda1") == ""


def test_a_disk_with_partitions_is_partitioned_even_when_blkid_prints_nothing(ops, monkeypatch, tmp_path):
    sysb, dev = fake_disk(tmp_path, bytes(2048))  # blank sectors, but vda1 and vda2 are listed under vda
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", sysb)
    monkeypatch.setattr(ops, "DEV", dev)
    monkeypatch.setattr(ops.os.path, "realpath", lambda p: "/dev/vda" if p.endswith("/dev/vda") else p)
    assert ops._partitioned("/dev/vda") is True
    assert ops._partitioned("/dev/vda1") is False  # a partition has no table of its own


def test_a_blank_disk_is_not_partitioned_and_a_gpt_or_mbr_disk_is(ops, monkeypatch, tmp_path):
    sysb, dev = fake_disk(tmp_path, bytes(2048))
    for child in ("vda1", "vda2"):  # no partitions listed, so only the sectors decide
        (tmp_path / "sys" / "devices" / "vda" / child / "partition").unlink()
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", sysb)
    monkeypatch.setattr(ops, "DEV", dev)
    monkeypatch.setattr(ops.os.path, "realpath", lambda p: "/dev/vda" if p.endswith("/dev/vda") else p)
    assert ops._partitioned("/dev/vda") is False
    (tmp_path / "dev" / "vda").write_bytes(gpt([GUID1]))
    assert ops._partitioned("/dev/vda") is True
    mbr = bytearray(2048)
    mbr[510:512] = b"\x55\xaa"
    (tmp_path / "dev" / "vda").write_bytes(bytes(mbr))
    assert ops._partitioned("/dev/vda") is True


def test_a_partitioned_disk_that_blkid_does_not_show_is_never_formatted(ops, monkeypatch):
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv)
        return ops_done(argv, "")  # busybox blkid prints nothing for a GPT disk

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_holders", lambda dev: [])
    monkeypatch.setattr(ops, "_partitioned", lambda dev: True)
    monkeypatch.setattr(ops, "require_tool", lambda command, package: calls.append(["need", package]))
    with pytest.raises(SystemExit, match="has a partition table"):
        ops.write_fstab([{"disk": "sdb", "mountpoint": "/data", "fstype": "ext4"}])
    assert not any(c[0].startswith("mkfs") for c in calls)


@pytest.mark.parametrize("offset,data,kind", [
    (0, b"LUKS\xba\xbe", "crypto_LUKS"),
    (512, b"LABELONE", "LVM2_member"),
    (4096, bytes.fromhex("fc4e2ba9"), "linux_raid_member"),   # metadata 1.2
    (0, bytes.fromhex("fc4e2ba9"), "linux_raid_member"),      # metadata 1.1
    (1048576 - 8192, bytes.fromhex("fc4e2ba9"), "linux_raid_member"),  # metadata 1.0
    (1048576 - 65536, bytes.fromhex("fc4e2ba9"), "linux_raid_member"),  # metadata 0.90
    (None, b"", ""),
])
def test_a_member_is_found_by_its_signature_when_blkid_knows_none(ops, monkeypatch, tmp_path, offset, data, kind):
    image = bytearray(1048576)  # 1 MiB, so 2048 sectors
    if offset is not None:
        image[offset:offset + len(data)] = data
    sysb, dev = fake_disk(tmp_path, bytes(image))
    (tmp_path / "sys" / "devices" / "vda" / "size").write_text("2048\n")
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", sysb)
    monkeypatch.setattr(ops, "DEV", dev)
    monkeypatch.setattr(ops.os.path, "realpath", lambda p: "/dev/vda" if p.endswith("/dev/vda") else p)
    assert ops._member_signature("/dev/vda") == kind


def test_a_member_that_blkid_does_not_show_is_never_formatted(ops, monkeypatch):
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv)
        return ops_done(argv, "")

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_holders", lambda dev: [])
    monkeypatch.setattr(ops, "_partitioned", lambda dev: False)
    monkeypatch.setattr(ops, "_member_signature", lambda dev: "LVM2_member")
    monkeypatch.setattr(ops, "require_tool", lambda command, package: calls.append(["need", package]))
    with pytest.raises(SystemExit, match="LVM2_member"):
        ops.write_fstab([{"disk": "sdb", "mountpoint": "/data", "fstype": "ext4"}])
    assert not any(c[0].startswith("mkfs") for c in calls)


def activate(ops, monkeypatch, members, config="ARRAY /dev/md/a metadata=1.2 UUID=1:2:3:4\n"):
    """activate_volumes with the given member kinds. Returns the commands that ran, in order."""
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv)
        return ops_done(argv, config if argv[:2] == ["mdadm", "--examine"] else "")

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_volume_members", lambda: set(members))
    monkeypatch.setattr(ops, "require_tool", lambda command, package: calls.append(["need", package]))
    ops.activate_volumes()
    return calls


def test_no_member_means_no_package_and_no_command(ops, monkeypatch):
    assert activate(ops, monkeypatch, []) == []


def test_an_array_is_assembled_before_the_volume_groups_start(ops, monkeypatch):
    written = []
    monkeypatch.setattr(ops, "_write_if_changed", lambda path, text: written.append((path, text)))
    calls = activate(ops, monkeypatch, ["linux_raid_member", "LVM2_member"])
    names = [" ".join(c) for c in calls]
    assert names.index("need mdadm") < names.index("mdadm --examine --scan")
    assemble = next(i for i, n in enumerate(names) if n.startswith("mdadm --assemble"))
    assert names.index("mdadm --examine --scan") < assemble < names.index("vgchange -ay")
    assert "need lvm2" in names and names[-1] == "mdev -s"
    assert written == [("/tmp/mdadm.conf", "ARRAY /dev/md/a metadata=1.2 UUID=1:2:3:4\n")]


def test_a_volume_group_alone_needs_no_mdadm(ops, monkeypatch):
    names = [" ".join(c) for c in activate(ops, monkeypatch, ["LVM2_member"])]
    assert "need lvm2" in names and "vgchange -ay" in names
    assert not any("mdadm" in n for n in names)


def test_an_array_alone_still_starts_the_volume_groups_that_may_sit_on_it(ops, monkeypatch):
    names = [" ".join(c) for c in activate(ops, monkeypatch, ["linux_raid_member"])]
    assert "need mdadm" in names and "vgchange -ay" in names


def test_the_volume_modules_load_before_any_tool_runs(ops, monkeypatch):
    names = [" ".join(c) for c in activate(ops, monkeypatch, ["LVM2_member"])]
    assert names[0] == "modprobe dm_mod" and "modprobe raid1" in names


def test_volume_members_come_from_disks_and_partitions_only(ops, monkeypatch, tmp_path):
    for name in ("vda", "vda1", "vdb", "dm-0", "md0", "loop0", "sr0"):
        (tmp_path / name).mkdir()
    kinds = {"/dev/vda1": "LVM2_member", "/dev/vdb": "linux_raid_member", "/dev/dm-0": "LVM2_member",
             "/dev/md0": "LVM2_member", "/dev/vda": ""}
    monkeypatch.setattr(ops, "SYS_CLASS_BLOCK", str(tmp_path))
    monkeypatch.setattr(ops, "_member_signature", lambda dev: kinds.get(dev, ""))
    assert ops._volume_members() == {"LVM2_member", "linux_raid_member"}
    kinds["/dev/vda1"] = kinds["/dev/vdb"] = ""
    assert ops._volume_members() == set()  # a volume or an array never counts as a member of itself


def test_write_fstab_starts_the_volumes_first_and_only_when_a_mount_exists(ops, monkeypatch):
    seen = []
    monkeypatch.setattr(ops, "activate_volumes", lambda: seen.append("activate"))
    ops.write_fstab([])
    assert seen == []
    with pytest.raises(SystemExit):
        ops.write_fstab([{"disk": "uuid:x", "mountpoint": "bad", "fstype": "ext4"}])
    assert seen == ["activate"]


@pytest.mark.parametrize("present", [False, True])
def test_pods_lose_the_internal_network_except_the_open_ports(ops, monkeypatch, present):
    calls = []

    def run(argv, env=None, check=True):
        calls.append(argv[4:])
        # -L and -C answer 0 when the chain and the jump exist: a second run of the script.
        probe = "-L" in argv or "-C" in argv
        return subprocess.CompletedProcess(argv, 1 if probe and not present else 0, "", "")

    monkeypatch.setattr(ops, "_run", run)
    ops.isolate_pods("10.10.0.0/24", [6443, 10250])
    chain = "K8S-APPLIANCE-PODS"
    rules = [c for c in calls if c[:2] == ["-A", chain]]
    assert rules == [["-A", chain, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "RETURN"],
                     ["-A", chain, "-p", "tcp", "--dport", "6443", "-j", "RETURN"],
                     ["-A", chain, "-p", "tcp", "--dport", "10250", "-j", "RETURN"],
                     ["-A", chain, "-j", "DROP"]]
    assert ["-F", chain] in calls
    assert (["-N", chain] in calls) is not present
    assert (["-I", "FORWARD", "-d", "10.10.0.0/24", "-j", chain] in calls) is not present
