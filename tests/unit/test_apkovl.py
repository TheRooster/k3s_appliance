import gzip
import io
import pathlib
import subprocess
import sys
import tarfile

ROOT = pathlib.Path(__file__).parents[2]
SCRIPT = ROOT / "installer" / "ansible" / "roles" / "worker_boot" / "files" / "apkovl.py"
HOOK = ROOT / "worker-images" / "hook"


def build(tmp_path, *packages):
    out = tmp_path / "apkovl.tar.gz"
    subprocess.run([sys.executable, str(SCRIPT), str(HOOK), str(out), *packages], check=True, capture_output=True)
    return out


def members(path):
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(path.read_bytes()))) as tar:
        return {m.name: (tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()}


def test_world_lists_each_package_once_in_order(tmp_path):
    files = members(build(tmp_path, "python3", "curl", "python3"))
    assert files["etc/apk/world"] == b"curl\npython3\n"


def test_the_hook_and_the_default_services_marker_are_there(tmp_path):
    files = members(build(tmp_path, "curl"))
    assert files["etc/local.d/k8s-appliance.start"] == (HOOK / "k8s-appliance.start").read_bytes()
    # The same hook file as in every operator image (generic worker ops plan, R6).
    assert files["usr/local/sbin/k8s-appliance-hook"] == (HOOK / "k8s-appliance-hook").read_bytes()
    assert "etc/.default_boot_services" in files
    assert "etc/runlevels/default/local" in files


def test_same_input_gives_the_same_bytes(tmp_path):
    first = build(tmp_path, "curl", "lvm2").read_bytes()
    (tmp_path / "apkovl.tar.gz").unlink()
    assert build(tmp_path, "lvm2", "curl").read_bytes() == first
