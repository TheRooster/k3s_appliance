import pytest
from app import create_app, ipxe

FILES = {"kernel": "vmlinuz", "initrd": "initrd", "root": "root.squashfs"}
ALPINE_FILES = {"kernel": "vmlinuz-lts", "initrd": "initramfs-lts", "modloop": "modloop-lts", "apkovl": "apkovl.tar.gz"}
# The kernel arguments that register_alpine.py stores, with ALPINE_KERNEL_ARGS="console=ttyS0 quiet".
ALPINE_ARGS = "alpine_repo=http://dl/alpine/v3.20/main modloop={url:modloop} apkovl={url:apkovl} console=ttyS0 quiet"


def entry(files=FILES, kernel_args=""):
    return {"files": files, "size": {}, "sha256": {}, "kernel_args": kernel_args}


def image(**changes):
    base = {"image_id": 4, "name": "debian13", "version": 2, "arches": {"aarch64": entry()}, "kernel_args": "",
            "state": "ready"}
    return dict(base, **changes)


ALPINE = image(image_id=1, name="alpine", version=3, kernel_args=ALPINE_ARGS,
               arches={"x86_64": entry(ALPINE_FILES), "aarch64": entry(ALPINE_FILES)})


def test_the_alpine_kernel_line_holds_the_arguments_of_the_builtin_boot_before_r3():
    # The arguments that boot_script gave at commit 5aa0bb2, with the files now under images/alpine/3/, and BOOTIF.
    lines = ipxe.image_script("http://10.0.0.1", ALPINE, "x86_64", "http://10.0.0.1/ipxe/discover.sh").splitlines()
    files = "http://10.0.0.1/ipxe/images/alpine/3/x86_64/"
    assert lines[1].startswith("kernel %svmlinuz-lts " % files)
    assert sorted(lines[1].split()[2:]) == sorted([
        "initrd=initramfs-lts", "ip=dhcp", "BOOTIF=01-${net0/mac:hexhyp}", "alpine_repo=http://dl/alpine/v3.20/main",
        "modloop=%smodloop-lts" % files, "apkovl=%sapkovl.tar.gz" % files,
        "k8s_script=http://10.0.0.1/ipxe/discover.sh", "console=ttyS0", "quiet"])
    assert lines[2:] == ["initrd %sinitramfs-lts" % files, "boot"]


def test_image_script_puts_the_root_url_into_the_kernel_arguments():
    script = ipxe.image_script("http://10.0.0.1", image(kernel_args="root=live:{url:root} rd.live.image"), "aarch64",
                               "http://10.0.0.1/bootstrap/tok")
    assert script == (
        "#!ipxe\nkernel http://10.0.0.1/ipxe/images/debian13/2/aarch64/vmlinuz initrd=initrd ip=dhcp "
        "BOOTIF=01-${net0/mac:hexhyp} k8s_script=http://10.0.0.1/bootstrap/tok "
        "root=live:http://10.0.0.1/ipxe/images/debian13/2/aarch64/root.squashfs rd.live.image\n"
        "initrd http://10.0.0.1/ipxe/images/debian13/2/aarch64/initrd\nboot\n")


def test_the_arguments_of_the_architecture_follow_those_of_the_image():
    found = image(kernel_args="quiet", arches={"aarch64": entry(kernel_args="console=ttyAMA0 x={url:root}")})
    line = ipxe.image_script("http://h", found, "aarch64", "http://h/s").splitlines()[1]
    assert line.endswith("k8s_script=http://h/s quiet console=ttyAMA0 x=http://h/ipxe/images/debian13/2/aarch64/"
                         "root.squashfs")


def test_the_base_url_keeps_its_trailing_slash():
    script = ipxe.image_script("http://h", image(kernel_args="archiso_http_srv={base_url}"), "aarch64", "http://h/s")
    assert script.splitlines()[1].endswith(" archiso_http_srv=http://h/ipxe/images/debian13/2/aarch64/")


def test_empty_kernel_arguments_leave_no_trailing_space():
    line = ipxe.image_script("http://h", image(), "aarch64", "http://h/s").splitlines()[1]
    assert line.endswith("k8s_script=http://h/s")


def make_files(root, name="debian13", version=2, arch="aarch64", files=FILES, skip=()):
    directory = root / "images" / name / str(version) / arch
    directory.mkdir(parents=True)
    for file in files.values():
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


def test_a_missing_file_of_any_role_is_named(tmp_path):
    make_files(tmp_path, name="alpine", version=3, files=ALPINE_FILES, skip=("modloop-lts",))
    problem = ipxe.image_problem(str(tmp_path), ALPINE, "aarch64")
    assert problem == "Image alpine version 3 is missing modloop-lts for aarch64"


def test_a_directory_in_place_of_a_file_is_refused(tmp_path):
    make_files(tmp_path, skip=("initrd",))
    (tmp_path / "images" / "debian13" / "2" / "aarch64" / "initrd").mkdir()
    problem = ipxe.image_problem(str(tmp_path), image(), "aarch64")
    assert problem == "Image debian13 version 2 is missing initrd for aarch64"


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b", ".hidden", "vm linuz", "x\necho", "vmlinuz\n", 5])
def test_an_image_file_name_with_a_path_or_a_space_is_refused(tmp_path, name):
    found = image(arches={"aarch64": entry(dict(FILES, kernel=name))})
    want = "Image debian13 version 2 has a bad kernel file name for aarch64"
    assert ipxe.image_problem(str(tmp_path), found, "aarch64") == want


class Db:
    """Answers the node query with node_row and the discovery query with discovery."""

    def __init__(self, node_row, discovery):
        self.node_row, self.discovery, self.row, self.booted, self.reboot = node_row, discovery, None, [], None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        if "FROM worker_nodes" in sql:
            self.row = self.node_row
        elif "FROM node_ops" in sql:
            assert args == (str(self.node_row[0]),)
            self.row = self.reboot
        elif "created_by = %s" in sql:
            self.row = self.discovery
        elif sql.startswith("UPDATE worker_nodes SET boot_image_id"):
            self.booted.append(args)
        else:
            raise AssertionError("unexpected SQL: " + sql)

    def fetchone(self):
        return self.row


def image_columns(found):
    return tuple(found[k] for k in ("image_id", "name", "version", "arches", "kernel_args", "state"))


ALPINE_ROW = image_columns(ALPINE)
DEBIAN_COLUMNS = image_columns(image(kernel_args="root={url:root}"))
NO_IMAGE = (None,) * 6


@pytest.fixture
def served(monkeypatch, tmp_path):
    """Calls /ipxe/node with a fake worker_nodes row. Returns the body and the tokens issued."""
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    monkeypatch.setenv("INTERNAL_IP", "10.0.0.1")
    monkeypatch.setenv("IPXE_ROOT", str(tmp_path))
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    make_files(tmp_path)
    make_files(tmp_path, name="alpine", version=3, files=ALPINE_FILES)
    issued = []
    monkeypatch.setattr(ipxe.leases, "leased_mac", lambda db: "aa:bb:cc:dd:ee:ff")
    monkeypatch.setattr(ipxe.bootstrap, "new_token", lambda: "tok")
    monkeypatch.setattr(ipxe.tokens, "issue", lambda db, node_id, token: issued.append((node_id, token)))
    client = create_app().test_client()

    monkeypatch.setattr(ipxe.bootstrap, "settings_from", lambda cfg: {})
    ready = {}

    def node_ready(settings, name):
        if isinstance(ready.get(name), Exception):
            raise ready[name]
        return ready.get(name, False)
    monkeypatch.setattr(ipxe.bootstrap, "node_ready", node_ready)

    def call(row, discovery=ALPINE_ROW, reboot=None, **query):
        db = Db(row, discovery)
        db.reboot = reboot
        call.db = db
        monkeypatch.setattr(ipxe, "get_db", lambda: db)
        response = client.get("/ipxe/node", query_string=dict({"mac": "aa:bb:cc:dd:ee:ff", "arch": "arm64"}, **query),
                              headers={"X-Appliance-Proxy": "s3cret", "X-Appliance-Listener": "internal"})
        return response.get_data(as_text=True), issued
    call.db, call.ready = None, ready
    return call


def test_a_configured_node_boots_the_image_of_its_pool(served):
    body, issued = served((7, {"hostname": "w1"}, "deb", None) + DEBIAN_COLUMNS)
    assert body.startswith("#!ipxe\nkernel http://10.0.0.1/ipxe/images/debian13/2/aarch64/vmlinuz ")
    assert ("k8s_script=http://10.0.0.1/bootstrap/tok "
            "root=http://10.0.0.1/ipxe/images/debian13/2/aarch64/root.squashfs\n") in body
    assert issued == [("7", "tok")]
    assert served.db.booted == [(4, 7)]


def test_discovery_records_no_boot_version(served):
    served(None)
    assert served.db.booted == []


def test_a_configured_node_on_builtin_alpine_boots_it_like_any_image(served):
    body, issued = served((7, {"hostname": "w1"}, "kube", None) + ALPINE_ROW)
    assert "kernel http://10.0.0.1/ipxe/images/alpine/3/aarch64/vmlinuz-lts " in body
    assert "k8s_script=http://10.0.0.1/bootstrap/tok" in body
    assert issued == [("7", "tok")]


def test_a_pool_without_an_image_gets_a_console_error_and_no_token(served):
    body, issued = served((7, {"hostname": "w1"}, "kube", None) + NO_IMAGE)
    assert body == "#!ipxe\necho Pool kube has no image\nsleep 30\nexit 1\n"
    assert issued == []


@pytest.mark.parametrize("row", [None, (7, None, "kube", None) + DEBIAN_COLUMNS])
def test_discovery_boots_the_newest_builtin_alpine_whatever_the_pool(served, row):
    body, issued = served(row)
    assert "kernel http://10.0.0.1/ipxe/images/alpine/3/aarch64/vmlinuz-lts " in body
    assert "k8s_script=http://10.0.0.1/ipxe/discover.sh" in body
    assert issued == []


def test_discovery_without_a_registered_alpine_gets_a_console_error(served):
    body, _ = served(None, discovery=None)
    assert body == "#!ipxe\necho No built-in Alpine image is registered\nsleep 30\nexit 1\n"


def test_an_image_with_a_missing_file_gets_a_console_error_and_no_token(served, tmp_path):
    (tmp_path / "images" / "debian13" / "2" / "aarch64" / "root.squashfs").unlink()
    body, issued = served((7, {"hostname": "w1"}, "deb", None) + DEBIAN_COLUMNS)
    assert body == "#!ipxe\necho Image debian13 version 2 is missing root.squashfs for aarch64\nsleep 30\nexit 1\n"
    assert issued == []


def test_an_unknown_architecture_is_a_bad_request(served):
    assert served(None, arch="mips", buildarch="mips")[0] == "bad request\n"


def test_a_node_that_k3s_calls_ready_gets_no_boot_script(served):
    served.ready["w1"] = True
    body, issued = served((7, {"hostname": "w1"}, "deb", "w1") + DEBIAN_COLUMNS)
    assert body == "k3s node w1 is Ready and has no open reboot\n"
    assert issued == [] and served.db.booted == []


def test_a_node_with_an_open_reboot_boots_while_k3s_still_calls_it_ready(served):
    served.ready["w1"] = True
    body, issued = served((7, {"hostname": "w1"}, "deb", "w1") + DEBIAN_COLUMNS, reboot=(1,))
    assert "k8s_script=http://10.0.0.1/bootstrap/tok " in body and issued == [("7", "tok")]


def test_a_node_that_is_down_boots(served):
    body, issued = served((7, {"hostname": "w1"}, "deb", "w1") + DEBIAN_COLUMNS)
    assert "k8s_script=http://10.0.0.1/bootstrap/tok " in body and issued == [("7", "tok")]


def test_no_answer_of_the_k3s_api_gives_no_boot_script(served):
    served.ready["w1"] = ipxe.bootstrap.Unavailable("the k3s API did not return node w1: timed out")
    body, issued = served((7, {"hostname": "w1"}, "deb", "w1") + DEBIAN_COLUMNS)
    assert body == "the k3s API did not return node w1: timed out\n" and issued == []
