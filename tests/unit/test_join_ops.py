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
    module = types.ModuleType("worker_ops")
    exec(compile(bootstrap._library(str(LIB)), "worker_ops", "exec"), module.__dict__)  # joined as the backend joins it
    return module


class FakeInit:
    name = "fake"

    def __init__(self, calls):
        self.calls = calls

    def detect(self):
        return True

    def start(self, service):
        self.calls.append((["start", service], None))

    def restart(self, service):
        self.calls.append((["restart", service], None))

    def state(self, service):
        return "stopped"

    def logs(self, service):
        return ""

    def report(self, service):
        return []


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
    monkeypatch.setattr(ops, "INITS", [FakeInit(calls)])
    return calls


def join(ops):
    ops.join_k3s("https://10.10.0.1:6443", "secret", "web1", {"appliance/pool": "deb"}, version="v1.37.3+k3s1")


@pytest.mark.parametrize("fs", ["overlayfs", "tmpfs"])
def test_a_diskless_node_gets_a_tmpfs_data_dir_and_the_native_snapshotter(ops, monkeypatch, fs):
    calls = fake_run(ops, monkeypatch, fs=fs)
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


def test_the_installer_gets_the_token_in_its_environment_and_the_init_starts_the_agent(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    join(ops)
    argv, env = next(c for c in calls if c[0][:2] == ["sh", "/tmp/k3s-install.sh"])
    assert "secret" not in " ".join(argv)
    assert env["K3S_TOKEN"] == "secret" and env["INSTALL_K3S_VERSION"] == "v1.37.3+k3s1"
    assert env["INSTALL_K3S_SKIP_SELINUX_RPM"] == "true" and env["INSTALL_K3S_SKIP_START"] == "true"
    assert calls[-1][0] == ["start", "k3s-agent"]


def test_selinux_labels_the_data_dir_and_the_binary_before_the_agent_starts(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch, selinux=True)
    join(ops)
    argvs = [argv for argv, _ in calls]
    start = argvs.index(["start", "k3s-agent"])
    assert argvs.index(["restorecon", "-v", "/usr/local/bin/k3s"]) < start
    assert argvs.index(["restorecon", "-R", "/var/lib/rancher"]) < start


def test_no_selinux_means_no_restorecon(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    join(ops)
    assert not any(argv[0] == "restorecon" for argv, _ in calls)


def test_the_library_holds_an_adapter_for_openrc_and_for_systemd(ops):
    assert sorted(a.name for a in ops.INITS) == ["openrc", "systemd"]


@pytest.mark.parametrize("present, name", [("/run/openrc", "openrc"), ("/run/systemd/system", "systemd")])
def test_the_adapter_follows_the_running_init(ops, monkeypatch, present, name):
    monkeypatch.setattr(ops.os.path, "isdir", lambda path: path == present)
    assert ops._init().name == name


def test_an_unknown_init_stops_the_script_and_names_pid_1(ops, monkeypatch):
    monkeypatch.setattr(ops.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(ops.os, "readlink", lambda path: "/bin/sh")
    with pytest.raises(SystemExit, match=r"PID 1 \(/bin/sh\).*openrc, systemd"):
        ops._init()


@pytest.mark.parametrize("out, state", [("active\n", "running"), ("activating\n", "starting"), ("failed\n", "stopped"),
                                        ("inactive\n", "stopped")])
def test_systemd_states(ops, monkeypatch, out, state):
    monkeypatch.setattr(ops, "_run", lambda argv, env=None, check=True: subprocess.CompletedProcess(argv, 3, out, ""))
    assert next(a for a in ops.INITS if a.name == "systemd").state("k3s-agent") == state


@pytest.mark.parametrize("out, state", [(" * status: started\n", "running"), (" * status: starting\n", "starting"),
                                        (" * status: crashed\n", "stopped"), (" * status: stopped\n", "stopped")])
def test_openrc_states(ops, monkeypatch, out, state):
    monkeypatch.setattr(ops, "_run", lambda argv, env=None, check=True: subprocess.CompletedProcess(argv, 0, out, ""))
    assert next(a for a in ops.INITS if a.name == "openrc").state("k3s-agent") == state


def test_a_tool_the_image_lacks_stops_the_script_with_its_package(ops, monkeypatch):
    monkeypatch.setattr(ops, "DRY", False)
    monkeypatch.setattr(ops.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit, match="mkfs.xfs.*xfsprogs"):
        ops.require_tool("mkfs.xfs", "xfsprogs")


def test_a_tool_the_image_has_is_used_as_it_is(ops, monkeypatch):
    monkeypatch.setattr(ops, "DRY", False)
    monkeypatch.setattr(ops.shutil, "which", lambda name: "/usr/sbin/" + name)
    ops.require_tool("vgchange", "lvm2")


def test_the_hostname_is_set_without_the_hostname_command(ops, monkeypatch):
    calls = fake_run(ops, monkeypatch)
    ops.set_hostname("web1")
    assert calls == []
    with pytest.raises(SystemExit):
        ops.set_hostname("bad name")


@pytest.mark.parametrize("udevadm, command", [("/usr/bin/udevadm", "udevadm"), (None, "mdev")])
def test_devices_settle_with_the_device_manager_the_image_has(ops, monkeypatch, udevadm, command):
    calls = fake_run(ops, monkeypatch)
    monkeypatch.setattr(ops.shutil, "which", lambda name: udevadm)
    ops._settle_devices()
    assert calls[0][0][0] == command


def test_the_template_calls_only_operations_of_the_library(ops):
    text = (LIB / "bootstrap.j2").read_text()
    for name in ("set_hostname", "wait_for_network", "write_fstab", "join_k3s", "report_active"):
        assert name + "(" in text and callable(getattr(ops, name))
