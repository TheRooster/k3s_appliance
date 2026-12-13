import importlib.util
import pathlib

import pytest

PATH = pathlib.Path(__file__).parents[2] / "templates" / "bootstrap" / "alpine_ops.py"


@pytest.fixture
def ops(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOTSTRAP_DRY_RUN", "1")
    monkeypatch.setenv("BOOTSTRAP_FSTAB", str(tmp_path / "fstab"))
    spec = importlib.util.spec_from_file_location("alpine_ops", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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
