import pathlib
import subprocess
import types

import pytest
from app import bootstrap

LIB = pathlib.Path(__file__).parents[2] / "templates" / "bootstrap"


@pytest.fixture
def ops(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOTSTRAP_DRY_RUN", "1")
    monkeypatch.setenv("BOOTSTRAP_FSTAB", str(tmp_path / "fstab"))
    module = types.ModuleType("systemd_ops")
    for name in ("common_ops.py", "systemd_ops.py"):      # joined the way the backend joins them
        exec(compile((LIB / name).read_text(), name, "exec"), module.__dict__)
    return module


def fake_run(ops, monkeypatch, fs="overlayfs", mounted=False, selinux=False):
    """Commands in order, with stat -f answering fs. Returns the list of argv and env pairs."""
    calls = []

    def run(argv, env=None, check=True):
        calls.append((argv, env))
        out = fs + "\n" if argv[:2] == ["stat", "-f"] else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(ops, "_run", run)
    monkeypatch.setattr(ops, "_mounted", lambda point: mounted)
    monkeypatch.setattr(ops, "_selinux", lambda: selinux)
    return calls


def join(ops):
    ops.join_k3s("https://10.10.0.1:6443", "secret", "web1", {"appliance/pool": "deb"}, version="v1.37.3+k3s1")


def test_a_diskless_node_gets_a_tmpfs_data_dir_and_the_native_snapshotter(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    join(ops)
    argvs = [argv for argv, _ in calls]
    assert ["mount", "-t", "tmpfs", "-o", "mode=0755", "tmpfs", "/var/lib/rancher"] in argvs
    install = next(argv for argv in argvs if argv[:2] == ["sh", "/tmp/k3s-install.sh"])
    assert install[install.index("--snapshotter") + 1] == "native"
    assert "appliance/pool=deb" in install


def test_a_disk_on_the_data_dir_keeps_overlayfs_and_gets_no_tmpfs(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch, fs="ext2/ext3", mounted=True)
    join(ops)
    argvs = [argv for argv, _ in calls]
    assert not any(argv[0] == "mount" for argv in argvs)
    assert not any("--snapshotter" in argv for argv in argvs)


def test_the_installer_gets_the_token_in_its_environment_and_starts_nothing(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    join(ops)
    argv, env = next(c for c in calls if c[0][:2] == ["sh", "/tmp/k3s-install.sh"])
    assert "secret" not in " ".join(argv)
    assert env["K3S_TOKEN"] == "secret" and env["INSTALL_K3S_VERSION"] == "v1.37.3+k3s1"
    assert env["INSTALL_K3S_SKIP_SELINUX_RPM"] == "true" and env["INSTALL_K3S_SKIP_START"] == "true"


def test_selinux_labels_the_data_dir_and_the_binary_before_the_agent_starts(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch, selinux=True)
    join(ops)
    argvs = [argv for argv, _ in calls]
    start = argvs.index(["systemctl", "start", "--no-block", "k3s-agent"])
    assert argvs.index(["restorecon", "-v", "/usr/local/bin/k3s"]) < start
    assert argvs.index(["restorecon", "-R", "/var/lib/rancher"]) < start


def test_no_selinux_means_no_restorecon(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    join(ops)
    assert not any(argv[0] == "restorecon" for argv, _ in calls)


def test_a_tool_the_image_lacks_stops_the_script_with_its_name(ops, monkeypatch):
    monkeypatch.setattr(ops, "DRY", False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(SystemExit, match="mkfs.xfs"):
        ops.install_package("xfsprogs")


def test_a_tool_the_image_has_is_used_as_it_is(ops, monkeypatch):
    monkeypatch.setattr(ops, "DRY", False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/sbin/" + name)
    ops.install_package("lvm2")


def test_the_hostname_is_set_without_the_hostname_command(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    ops.set_hostname("web1")
    assert calls == []
    with pytest.raises(SystemExit):
        ops.set_hostname("bad name")


def test_the_shipped_systemd_library_compiles_and_defines_what_common_ops_calls():
    lib = str(LIB)
    text = bootstrap._library(lib, "systemd")
    compile(text, "systemd_ops", "exec")
    for name in ("install_package", "_wait_for_modules", "_settle_devices", "configure_network", "join_k3s"):
        assert "def %s(" % name in text


def test_a_pool_with_an_image_runs_the_systemd_library():
    assert bootstrap.script_os({"os": "alpine"}, 7) == "systemd"
    assert bootstrap.script_os({"os": "alpine"}, None) == "alpine"
