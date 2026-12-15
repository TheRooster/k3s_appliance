import json

import pytest
from app import create_app, ipxe

ALPINE_FILES = {"kernel": "vmlinuz-lts", "initrd": "initramfs-lts", "modloop": "modloop-lts"}
MANIFEST = {"repo": "http://dl/alpine/v3.20/main", "kernel_args": "console=ttyS0 quiet",
            "arches": {"x86_64": ALPINE_FILES, "aarch64": ALPINE_FILES}}
FILES = {"kernel": "vmlinuz", "initrd": "initrd", "root": "root.squashfs"}


def image(**changes):
    base = {"name": "debian13", "version": 2, "arches": {"aarch64": FILES}, "kernel_args": "", "state": "ready"}
    return dict(base, **changes)


def test_the_alpine_script_is_the_one_from_before_images():
    # Pinned from boot_script at commit 5aa0bb2.
    assert ipxe.boot_script("http://10.0.0.1", MANIFEST, "x86_64", "http://10.0.0.1/ipxe/discover.sh") == (
        "#!ipxe\nkernel http://10.0.0.1/ipxe/alpine/x86_64/vmlinuz-lts initrd=initramfs-lts ip=dhcp "
        "alpine_repo=http://dl/alpine/v3.20/main modloop=http://10.0.0.1/ipxe/alpine/x86_64/modloop-lts "
        "apkovl=http://10.0.0.1/ipxe/alpine/apkovl.tar.gz k8s_script=http://10.0.0.1/ipxe/discover.sh "
        "console=ttyS0 quiet\n"
        "initrd http://10.0.0.1/ipxe/alpine/x86_64/initramfs-lts\nboot\n")
    manifest = dict(MANIFEST)
    del manifest["kernel_args"]
    assert ipxe.boot_script("http://10.0.0.1", manifest, "aarch64", "http://10.0.0.1/bootstrap/tok") == (
        "#!ipxe\nkernel http://10.0.0.1/ipxe/alpine/aarch64/vmlinuz-lts initrd=initramfs-lts ip=dhcp "
        "alpine_repo=http://dl/alpine/v3.20/main modloop=http://10.0.0.1/ipxe/alpine/aarch64/modloop-lts "
        "apkovl=http://10.0.0.1/ipxe/alpine/apkovl.tar.gz k8s_script=http://10.0.0.1/bootstrap/tok\n"
        "initrd http://10.0.0.1/ipxe/alpine/aarch64/initramfs-lts\nboot\n")


def test_image_script_puts_the_root_url_into_the_kernel_arguments():
    script = ipxe.image_script("http://10.0.0.1", image(kernel_args="root=live:{root_url} rd.live.image"), "aarch64",
                               "http://10.0.0.1/bootstrap/tok")
    assert script == (
        "#!ipxe\nkernel http://10.0.0.1/ipxe/images/debian13/2/aarch64/vmlinuz initrd=initrd ip=dhcp "
        "BOOTIF=01-${net0/mac:hexhyp} k8s_script=http://10.0.0.1/bootstrap/tok "
        "root=live:http://10.0.0.1/ipxe/images/debian13/2/aarch64/root.squashfs rd.live.image\n"
        "initrd http://10.0.0.1/ipxe/images/debian13/2/aarch64/initrd\nboot\n")


def test_the_base_url_keeps_its_trailing_slash():
    script = ipxe.image_script("http://h", image(kernel_args="archiso_http_srv={base_url}"), "aarch64", "http://h/s")
    assert script.splitlines()[1].endswith(" archiso_http_srv=http://h/ipxe/images/debian13/2/aarch64/")


def test_empty_kernel_arguments_leave_no_trailing_space():
    line = ipxe.image_script("http://h", image(), "aarch64", "http://h/s").splitlines()[1]
    assert line.endswith("k8s_script=http://h/s")


def make_files(root, name="debian13", version=2, arch="aarch64", skip=()):
    directory = root / "images" / name / str(version) / arch
    directory.mkdir(parents=True)
    for file in FILES.values():
        if file not in skip:
            (directory / file).write_text("x")


def test_a_ready_image_with_all_files_has_no_problem(tmp_path):
    make_files(tmp_path)
    assert ipxe.image_problem(str(tmp_path), image(), "aarch64") is None


def test_an_image_that_is_still_uploading_is_refused(tmp_path):
    make_files(tmp_path)
    problem = ipxe.image_problem(str(tmp_path), image(state="uploading"), "aarch64")
    assert problem == "Image debian13 version 2 is not ready"


def test_an_image_without_the_architecture_is_refused(tmp_path):
    make_files(tmp_path)
    problem = ipxe.image_problem(str(tmp_path), image(), "x86_64")
    assert problem == "Image debian13 version 2 has no x86_64 files"


def test_a_missing_file_is_named(tmp_path):
    make_files(tmp_path, skip=("root.squashfs",))
    problem = ipxe.image_problem(str(tmp_path), image(), "aarch64")
    assert problem == "Image debian13 version 2 is missing root.squashfs for aarch64"


def test_a_directory_in_place_of_a_file_is_refused(tmp_path):
    make_files(tmp_path, skip=("initrd",))
    (tmp_path / "images" / "debian13" / "2" / "aarch64" / "initrd").mkdir()
    problem = ipxe.image_problem(str(tmp_path), image(), "aarch64")
    assert problem == "Image debian13 version 2 is missing initrd for aarch64"


class Cursor:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        pass

    def fetchone(self):
        return self.row


class Db(Cursor):
    def cursor(self):
        return self


@pytest.fixture
def served(monkeypatch, tmp_path):
    """Calls /ipxe/node with a fake worker_nodes row. Returns the body and the tokens issued."""
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    monkeypatch.setenv("INTERNAL_IP", "10.0.0.1")
    monkeypatch.setenv("IPXE_ROOT", str(tmp_path))
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    (tmp_path / "alpine").mkdir()
    (tmp_path / "alpine" / "manifest.json").write_text(json.dumps(MANIFEST))
    make_files(tmp_path)
    issued = []
    monkeypatch.setattr(ipxe.leases, "leased_mac", lambda db: "aa:bb:cc:dd:ee:ff")
    monkeypatch.setattr(ipxe.bootstrap, "new_token", lambda: "tok")
    monkeypatch.setattr(ipxe.tokens, "issue", lambda db, node_id, token: issued.append((node_id, token)))
    client = create_app().test_client()

    def call(row, **query):
        monkeypatch.setattr(ipxe, "get_db", lambda: Db(row))
        response = client.get("/ipxe/node", query_string=dict({"mac": "aa:bb:cc:dd:ee:ff", "arch": "arm64"}, **query),
                              headers={"X-Appliance-Proxy": "s3cret", "X-Appliance-Listener": "internal"})
        return response.get_data(as_text=True), issued
    return call


IMAGE_COLUMNS = ("debian13", 2, {"aarch64": FILES}, "root={root_url}", "ready")


def test_a_node_in_a_pool_with_an_image_boots_the_image(served):
    body, issued = served((7, "pending", {"hostname": "w1"}) + IMAGE_COLUMNS)
    assert body.startswith("#!ipxe\nkernel http://10.0.0.1/ipxe/images/debian13/2/aarch64/vmlinuz ")
    assert ("k8s_script=http://10.0.0.1/bootstrap/tok "
            "root=http://10.0.0.1/ipxe/images/debian13/2/aarch64/root.squashfs\n") in body
    assert issued == [("7", "tok")]


def test_a_node_in_a_pool_without_an_image_boots_alpine(served):
    body, issued = served((7, "pending", {"hostname": "w1"}, None, None, None, None, None))
    assert "/ipxe/alpine/aarch64/vmlinuz-lts" in body
    assert issued == [("7", "tok")]


def test_discovery_stays_on_alpine_with_an_image_assigned(served):
    body, issued = served((7, "pending", None) + IMAGE_COLUMNS)
    assert "/ipxe/alpine/aarch64/vmlinuz-lts" in body
    assert "k8s_script=http://10.0.0.1/ipxe/discover.sh" in body
    assert issued == []


def test_an_image_node_boots_without_the_alpine_manifest(served, tmp_path):
    (tmp_path / "alpine" / "manifest.json").unlink()
    body, _ = served((7, "pending", {"hostname": "w1"}) + IMAGE_COLUMNS)
    assert "/ipxe/images/debian13/2/aarch64/vmlinuz " in body


def test_an_image_with_a_missing_file_gets_a_console_error_and_no_token(served, tmp_path):
    (tmp_path / "images" / "debian13" / "2" / "aarch64" / "root.squashfs").unlink()
    body, issued = served((7, "pending", {"hostname": "w1"}) + IMAGE_COLUMNS)
    assert body == "#!ipxe\necho Image debian13 version 2 is missing root.squashfs for aarch64\nsleep 30\nexit 1\n"
    assert issued == []


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b", ".hidden", "vm linuz", "x\necho", "vmlinuz\n", 5])
def test_an_image_file_name_with_a_path_or_a_space_is_refused(tmp_path, name):
    image = {"name": "debian13", "version": 2, "state": "ready", "kernel_args": "",
             "arches": {"aarch64": {"kernel": name, "initrd": "initrd", "root": "root.squashfs"}}}
    want = "Image debian13 version 2 has a bad kernel file name for aarch64"
    assert ipxe.image_problem(str(tmp_path), image, "aarch64") == want
