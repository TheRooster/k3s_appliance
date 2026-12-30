import datetime
import hashlib

import pytest
from app import auth, create_app, images, ipxe, pools
from app.validate import Invalid

KERNEL = bytes(0x38) + b"ARM\x64" + bytes(200)
INITRD = b"\x28\xb5\x2f\xfd" + bytes(100)
ROOT = b"hsqs" + bytes(3000)
CONTENT = {"kernel": KERNEL, "initrd": INITRD, "root": ROOT}
NAMES = {"kernel": "vmlinuz", "initrd": "initrd", "root": "root.squashfs"}


def declared(content=CONTENT, **changes):
    files = {role: {"name": NAMES[role], "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
             for role, data in content.items()}
    return dict({"name": "debian13", "kernel_args": "boot=live fetch={url:root}",
                 "arches": {"aarch64": {"files": files}}}, **changes)


def test_kernel_args_with_both_placeholders_are_accepted():
    args = "archiso_http_srv={base_url}../ archisobasedir=. root=live:{url:root} console=ttyS0,115200"
    assert images.parse_kernel_args(args, {"kernel", "initrd", "root"}) == args


@pytest.mark.parametrize("args", ["a\nkernel x", "a\tb", "a\x7f", "café", "x=${net0/mac}", "x=$y", "{other}",
                                  "{url:root", "a } b", "quiet || shell", "quiet && shell", "quiet ; shell",
                                  "quiet;shell", "quiet||shell", "a&&b", "x" * 1025, 5, None, "{root_url}",
                                  "modloop={url:modloop}", "{url:Root}"])
def test_kernel_args_that_could_change_the_ipxe_script_are_refused(args):
    with pytest.raises(Invalid):
        images.parse_kernel_args(args, {"kernel", "initrd", "root"})


def test_parse_image_keeps_the_file_names_where_ipxe_reads_them():
    entry = images.parse_image(declared())["arches"]["aarch64"]
    assert entry["files"] == NAMES and entry["kernel_args"] == ""
    assert entry["size"]["root"] == len(ROOT)
    assert entry["sha256"]["kernel"] == hashlib.sha256(KERNEL).hexdigest()


def test_an_architecture_may_add_roles_and_its_own_kernel_args():
    body = declared(kernel_args="")
    body["arches"]["aarch64"]["files"]["modloop"] = {"name": "modloop-virt", "size": 5, "sha256": "a" * 64}
    body["arches"]["aarch64"]["kernel_args"] = "modloop={url:modloop} console=ttyAMA0"
    entry = images.parse_image(body)["arches"]["aarch64"]
    assert entry["files"]["modloop"] == "modloop-virt"
    assert entry["kernel_args"] == "modloop={url:modloop} console=ttyAMA0"


def test_image_kernel_args_may_name_only_roles_that_every_architecture_has():
    body = declared()
    body["arches"]["x86_64"] = {"files": {r: dict(f) for r, f in body["arches"]["aarch64"]["files"].items()
                                          if r != "root"}}
    with pytest.raises(Invalid, match="no root file"):
        images.parse_image(body)


def bad_file(**changes):
    body = declared()
    body["arches"]["aarch64"]["files"]["kernel"].update(changes)
    return body


def without(role):
    body = declared()
    del body["arches"]["aarch64"]["files"][role]
    return body


def with_role(role):
    body = declared()
    body["arches"]["aarch64"]["files"][role] = {"name": "x" + role, "size": 1, "sha256": "a" * 64}
    return body


@pytest.mark.parametrize("body", [
    None, declared(name="Debian"), declared(name="a" * 64), declared(arches={}), declared(arches={"mips": {}}),
    declared(arches={"aarch64": {"kernel": {}}}), bad_file(name="../x"), bad_file(name=".hidden"),
    bad_file(size=True), bad_file(size=0), bad_file(sha256="ab"), bad_file(extra=1), bad_file(name="initrd"),
    without("initrd"), without("kernel"), with_role("Root"), with_role("a/b"),
    declared(arches={"aarch64": {"files": {}, "other": 1}}),
])
def test_parse_image_refuses_bad_declarations(body):
    with pytest.raises(Invalid):
        images.parse_image(body)


@pytest.mark.parametrize("arch,role,head", [
    ("x86_64", "kernel", bytes(0x202) + b"HdrS"), ("aarch64", "kernel", b"\x1f\x8b\x08"),
    ("aarch64", "kernel", b"MZ\x00\x00zimg"), ("aarch64", "initrd", b"070701"), ("aarch64", "initrd", b"\x1f\x8b"),
    ("aarch64", "initrd", b"\xfd7zXZ\x00"), ("aarch64", "initrd", b"\x02\x21\x4c\x18"),
])
def test_known_file_types_pass(arch, role, head):
    assert images.type_problem(arch, role, head + bytes(600)) is None


@pytest.mark.parametrize("arch,role,head,problem", [
    ("x86_64", "kernel", KERNEL, "is not a Linux kernel for x86_64"),
    ("aarch64", "kernel", bytes(0x202) + b"HdrS", "is not a Linux kernel for aarch64"),
    ("aarch64", "initrd", ROOT, "is not a gzip, zstd, xz, lz4 or cpio initramfs"),
])
def test_a_file_of_the_wrong_type_is_named(arch, role, head, problem):
    assert images.type_problem(arch, role, head) == problem


def test_only_the_kernel_and_the_initrd_have_a_type_check():
    assert images.type_problem("aarch64", "root", INITRD) is None
    assert images.type_problem("aarch64", "apkovl", b"\x1f\x8b") is None


class Db:
    """worker_images, node_pools and audit_log in memory, for the statements of images.py and pools.py."""

    def __init__(self):
        self.images, self.pools, self.audit, self.result = {}, {"kube": None}, [], []
        # image_copies as {(image_id, node_id)}, image_hosts as {node_id: live}
        self.copies, self.hosts, self.nodes = set(), {}, {"admin1"}

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        args = [getattr(a, "adapted", a) for a in args]
        image = self.images.get(args[0]) if args else None
        self.result = []
        if sql.startswith("SELECT coalesce(max(version)"):
            self.result = [(max([i["version"] for i in self.images.values() if i["name"] == args[0]] or [0]) + 1,)]
        elif sql.startswith("INSERT INTO worker_images"):
            image_id = len(self.images) + 1
            self.images[image_id] = dict(zip(("name", "version", "arches", "kernel_args", "created_by"), args),
                                         state="uploading", created_at=datetime.datetime(2026, 12, 27))
            self.result = [(image_id,)]
        elif sql.startswith("INSERT INTO audit_log"):
            self.audit.append(tuple(args))
        elif sql.startswith("SELECT state, arches FROM worker_images"):
            self.result = [(image["state"], image["arches"])] if image else []
        elif sql.startswith("SELECT name, version, state, arches FROM worker_images"):
            self.result = [(image["name"], image["version"], image["state"], image["arches"])] if image else []
        elif sql.startswith("SELECT name, version, state FROM worker_images"):
            self.result = [(image["name"], image["version"], image["state"])] if image else []
        elif sql.startswith("SELECT name, version FROM worker_images"):
            self.result = [(image["name"], image["version"])] if image else []
        elif sql.startswith("UPDATE worker_images SET state = 'ready'"):
            image["state"] = "ready"
        elif sql.startswith("SELECT name FROM node_pools WHERE image_id"):
            self.result = [(name,) for name, used in sorted(self.pools.items()) if used == args[0]]
        elif sql.startswith("DELETE FROM worker_images"):
            del self.images[args[0]]
        elif sql.startswith("SELECT image_id FROM node_pools"):
            self.result = [(self.pools[args[0]],)] if args[0] in self.pools else []
        elif sql.startswith("UPDATE node_pools SET image_id"):
            self.pools[args[1]] = args[0]
        elif sql.startswith("SELECT i.image_id") and "created_by = %s" in sql:
            found = sorted((i["version"], k) for k, i in self.images.items()
                           if (i["name"], i["created_by"], i["state"]) == (args[0], args[1], "ready"))
            if found:
                i = self.images[found[-1][1]]
                self.result = [(found[-1][1], i["name"], i["version"], i["arches"], i["kernel_args"], i["state"])]
        elif sql.startswith("SELECT i.image_id"):
            self.result = [(k, i["name"], i["version"], i["state"], i["arches"], i["kernel_args"], i["created_by"],
                            i["created_at"], [p for p, used in sorted(self.pools.items()) if used == k],
                            sorted(n for c, n in self.copies if c == k), 0)
                           for k, i in sorted(self.images.items())]
        elif sql.startswith("SELECT node_id FROM image_hosts"):
            self.result = [(n,) for n, live in sorted(self.hosts.items()) if live]
        elif sql.startswith("INSERT INTO image_copies"):
            if args[1] in self.nodes:
                self.copies.add((args[0], args[1]))
        elif sql.startswith("SELECT h.node_id FROM image_hosts"):
            self.result = [(n,) for n, live in sorted(self.hosts.items()) if live and (args[1], n) not in self.copies]
        elif sql.startswith("SELECT count(*) FROM image_copies"):
            self.result = [(len([c for c in self.copies if c[0] == args[0]]),)]
        elif not sql.startswith(("SELECT pg_advisory_xact_lock", "SELECT pg_notify")):
            raise AssertionError("unexpected SQL: " + sql)

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


@pytest.fixture
def api(monkeypatch, tmp_path):
    """A logged-in client on a fake database, with IPXE_ROOT in tmp_path."""
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    monkeypatch.setenv("IPXE_ROOT", str(tmp_path))
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    (tmp_path / "images").mkdir()
    db = Db()
    monkeypatch.setattr(images, "get_db", lambda: db)
    monkeypatch.setattr(pools, "get_db", lambda: db)
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, frozenset({("*", "*", "*")})))
    monkeypatch.setattr(images, "node_id", lambda: "admin1")
    client = create_app().test_client()
    with client.session_transaction() as s:
        s["user"] = "admin"
    client.db = db
    client.root = tmp_path
    return client


HEADERS = {"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin"}


def call(api, method, path, **kwargs):
    response = api.open(path, method=method, headers=HEADERS, **kwargs)
    return response.status_code, response.get_json()


def put(api, image_id, role, data, offset, arch="aarch64"):
    return call(api, "PUT", "/api/images/%d/files/%s/%s?offset=%d" % (image_id, arch, role, offset), data=data,
                content_type="application/octet-stream")


def uploaded(api, content=CONTENT, upload=CONTENT):
    """The id of an image declared with content and sent as upload, in one chunk per file."""
    status, body = call(api, "POST", "/api/images", json=declared(content))
    assert status == 201
    for role, data in upload.items():
        assert put(api, body["id"], role, data, 0)[0] == 200
    return body["id"]


def test_create_picks_the_next_version_and_writes_an_audit_row(api):
    assert call(api, "POST", "/api/images", json=declared()) == (
        201, {"id": 1, "name": "debian13", "version": 1, "state": "uploading"})
    assert call(api, "POST", "/api/images", json=declared())[1]["version"] == 2
    user, action, obj, detail = api.db.audit[0]
    assert (user, action, obj) == ("admin", "image_create", "image debian13 version 1")
    assert detail["sha256"]["aarch64"]["root"] == hashlib.sha256(ROOT).hexdigest()


def test_create_refuses_bad_kernel_args(api):
    status, body = call(api, "POST", "/api/images", json=declared(kernel_args="quiet\nshell"))
    assert status == 400 and "printable ASCII" in body["error"]
    assert api.db.images == {} and api.db.audit == []


def test_create_refuses_an_upload_that_leaves_less_than_the_reserve(api, monkeypatch):
    space = images.shutil.disk_usage(str(api.root))
    monkeypatch.setattr(images.shutil, "disk_usage", lambda path: space._replace(free=images.RESERVE_BYTES + 100))
    status, body = call(api, "POST", "/api/images", json=declared())
    assert status == 507 and "bytes free" in body["error"]
    assert api.db.images == {}


def test_chunks_append_at_the_staged_offset(api):
    image_id = call(api, "POST", "/api/images", json=declared())[1]["id"]
    assert put(api, image_id, "root", ROOT[:1000], 0) == (200, {"offset": 1000, "size": len(ROOT)})
    # A retry of a chunk that arrived learns where to go on.
    status, body = put(api, image_id, "root", ROOT[:1000], 0)
    assert status == 409 and body["offset"] == 1000
    assert put(api, image_id, "root", ROOT[1000:], 1000)[0] == 200
    assert (api.root / "images" / ".staging" / "1" / "aarch64" / "root").read_bytes() == ROOT


def test_a_chunk_past_the_declared_size_is_refused(api):
    image_id = call(api, "POST", "/api/images", json=declared())[1]["id"]
    status, body = put(api, image_id, "initrd", INITRD + b"x", 0)
    assert status == 400 and "past the declared size" in body["error"]


def test_a_chunk_may_be_8_mb_and_no_more(api):
    big = b"\x1f\x8b" + bytes(images.CHUNK_BYTES - 2)
    image_id = call(api, "POST", "/api/images", json=declared(dict(CONTENT, initrd=big)))[1]["id"]
    assert put(api, image_id, "initrd", big, 0)[0] == 200
    assert put(api, image_id, "root", ROOT + bytes(images.CHUNK_BYTES), 0)[0] == 413


def test_other_routes_keep_the_64_kb_limit(api):
    body = declared(kernel_args="x" * 70000)
    assert api.post("/api/images", json=body, headers=HEADERS).status_code == 413


@pytest.mark.parametrize("path,status", [("/api/images/1/files/mips/root?offset=0", 404),
                                         ("/api/images/1/files/aarch64/modloop?offset=0", 404),
                                         ("/api/images/1/files/aarch64/root", 400),
                                         ("/api/images/1/files/aarch64/root?offset=-1", 400),
                                         ("/api/images/9/files/aarch64/root?offset=0", 404),
                                         ("/api/images/1/files/x86_64/root?offset=0", 404)])
def test_a_chunk_for_an_unknown_file_is_refused(api, path, status):
    call(api, "POST", "/api/images", json=declared())
    assert call(api, "PUT", path, data=b"x", content_type="application/octet-stream")[0] == status


def test_finish_moves_the_files_where_ipxe_serves_them(api):
    image_id = uploaded(api)
    assert call(api, "POST", "/api/images/%d/finish" % image_id) == (
        200, {"id": 1, "name": "debian13", "version": 1, "state": "ready"})
    directory = api.root / "images" / "debian13" / "1" / "aarch64"
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == {NAMES[r]: d for r, d in CONTENT.items()}
    assert not (api.root / "images" / ".staging" / "1").exists()
    assert ipxe.image_problem(str(api.root), api.db.images[1], "aarch64") is None
    assert [row[1] for row in api.db.audit] == ["image_create", "image_finish"]


def test_a_ready_image_takes_no_more_chunks(api):
    image_id = uploaded(api)
    call(api, "POST", "/api/images/%d/finish" % image_id)
    status, body = put(api, image_id, "root", b"x", len(ROOT))
    assert status == 409 and "cannot change" in body["error"]
    assert call(api, "POST", "/api/images/%d/finish" % image_id)[0] == 409


def test_finish_names_a_file_with_the_wrong_sum_and_keeps_the_image_uploading(api):
    image_id = uploaded(api, upload=dict(CONTENT, root=b"hsqs" + bytes(2999) + b"x"))
    status, body = call(api, "POST", "/api/images/%d/finish" % image_id)
    assert status == 422
    assert body["error"].startswith("aarch64 root root.squashfs has sha256 ")
    assert api.db.images[image_id]["state"] == "uploading"
    assert not (api.root / "images" / "debian13").exists()


def test_finish_names_a_file_of_the_wrong_type(api):
    image_id = uploaded(api, content=dict(CONTENT, initrd=ROOT), upload=dict(CONTENT, initrd=ROOT))
    status, body = call(api, "POST", "/api/images/%d/finish" % image_id)
    assert (status, body["error"]) == (422, "aarch64 initrd initrd is not a gzip, zstd, xz, lz4 or cpio initramfs")


def test_finish_names_a_short_or_missing_file(api):
    image_id = uploaded(api, upload={"kernel": KERNEL, "initrd": INITRD[:10]})
    status, body = call(api, "POST", "/api/images/%d/finish" % image_id)
    assert status == 422
    assert body["problems"] == ["aarch64 initrd initrd has 10 of %d bytes" % len(INITRD),
                                "aarch64 root root.squashfs is not uploaded"]


def test_finish_runs_again_after_the_files_moved(api, monkeypatch):
    image_id = uploaded(api)
    record = images.audit.record

    def database_gone(*args):
        raise RuntimeError("database gone")
    monkeypatch.setattr(images.audit, "record", database_gone)
    assert api.post("/api/images/%d/finish" % image_id, headers=HEADERS).status_code == 500
    monkeypatch.setattr(images.audit, "record", record)
    api.db.images[image_id]["state"] = "uploading"  # the fake database has no rollback
    assert call(api, "POST", "/api/images/%d/finish" % image_id)[0] == 200


def test_finish_records_the_copy_on_this_admin_node(api):
    image_id = uploaded(api)
    call(api, "POST", "/api/images/%d/finish" % image_id)
    assert api.db.copies == {(image_id, "admin1")}


def test_a_version_missing_on_a_live_admin_node_cannot_go_to_a_pool(api):
    image_id = uploaded(api)
    call(api, "POST", "/api/images/%d/finish" % image_id)
    api.db.hosts = {"admin1": True, "admin2": True, "admin3": False}
    status, body = call(api, "PUT", "/api/pools/kube/image", json={"image_id": image_id})
    assert (status, body["lacking"]) == (409, ["admin2"])
    api.db.copies.add((image_id, "admin2"))
    assert call(api, "PUT", "/api/pools/kube/image", json={"image_id": image_id})[0] == 200


def test_a_version_with_no_recorded_copy_cannot_go_to_a_pool(api):
    image_id = uploaded(api)
    call(api, "POST", "/api/images/%d/finish" % image_id)
    api.db.copies.clear()
    status, body = call(api, "PUT", "/api/pools/kube/image", json={"image_id": image_id})
    assert status == 409 and "no copy is recorded" in body["error"]


def test_an_uploading_image_cannot_go_to_a_pool(api):
    image_id = uploaded(api)
    status, body = call(api, "PUT", "/api/pools/kube/image", json={"image_id": image_id})
    assert (status, body["error"]) == (409, "image debian13 version 1 is still uploading")
    assert api.db.pools["kube"] is None


def test_assign_writes_an_audit_row_with_the_previous_version(api):
    first, second = uploaded(api), uploaded(api)
    for image_id in (first, second):
        call(api, "POST", "/api/images/%d/finish" % image_id)
    assert call(api, "PUT", "/api/pools/kube/image", json={"image_id": first}) == (200, {"pool": "kube", "image_id": 1})
    assert call(api, "PUT", "/api/pools/kube/image", json={"image_id": second})[0] == 200
    assert api.db.audit[-1][1:] == ("image_assign", "pool kube",
                                    {"image_id": 2, "previous_image_id": 1, "name": "debian13", "version": 2})


@pytest.mark.parametrize("pool,body,status", [("kube", {}, 400), ("kube", {"image_id": "1"}, 400),
                                              ("kube", {"image_id": True}, 400), ("kube", {"image_id": 9}, 404),
                                              ("kube", {"image_id": None}, 400), ("nope", {"image_id": 9}, 404)])
def test_assign_refuses_bad_requests(api, pool, body, status):
    assert call(api, "PUT", "/api/pools/%s/image" % pool, json=body)[0] == status


def test_delete_is_refused_while_a_pool_uses_the_version(api):
    image_id = uploaded(api)
    call(api, "POST", "/api/images/%d/finish" % image_id)
    call(api, "PUT", "/api/pools/kube/image", json={"image_id": image_id})
    status, body = call(api, "DELETE", "/api/images/%d" % image_id)
    assert (status, body["pools"]) == (409, ["kube"])
    assert (api.root / "images" / "debian13" / "1" / "aarch64" / "vmlinuz").exists()


def test_delete_removes_the_files_and_writes_an_audit_row(api):
    finished = uploaded(api)
    call(api, "POST", "/api/images/%d/finish" % finished)
    staging = uploaded(api)
    assert api.delete("/api/images/%d" % finished, headers=HEADERS).status_code == 204
    assert api.delete("/api/images/%d" % staging, headers=HEADERS).status_code == 204
    assert not (api.root / "images" / "debian13").exists()
    assert not (api.root / "images" / ".staging" / str(staging)).exists()
    assert [row[1:3] for row in api.db.audit[-2:]] == [("image_delete", "image debian13 version 1"),
                                                       ("image_delete", "image debian13 version 2")]
    assert call(api, "DELETE", "/api/images/%d" % finished)[0] == 404


def test_the_version_that_discovery_boots_cannot_be_deleted(api):
    older, newest = uploaded(api), uploaded(api)
    for image_id in (older, newest):
        call(api, "POST", "/api/images/%d/finish" % image_id)
        api.db.images[image_id].update(name="alpine", created_by="installer")
    status, body = call(api, "DELETE", "/api/images/%d" % newest)
    assert status == 409 and "discovery" in body["error"]
    assert api.delete("/api/images/%d" % older, headers=HEADERS).status_code == 204


def test_an_extra_role_is_uploaded_and_moved_like_the_others(api):
    body = declared()
    body["arches"]["aarch64"]["files"]["modloop"] = {"name": "modloop-virt", "size": 3,
                                                     "sha256": hashlib.sha256(b"abc").hexdigest()}
    image_id = call(api, "POST", "/api/images", json=body)[1]["id"]
    for role, data in dict(CONTENT, modloop=b"abc").items():
        assert put(api, image_id, role, data, 0)[0] == 200
    assert call(api, "POST", "/api/images/%d/finish" % image_id)[0] == 200
    assert (api.root / "images" / "debian13" / "1" / "aarch64" / "modloop-virt").read_bytes() == b"abc"


def test_the_list_shows_state_progress_and_pools(api):
    image_id = uploaded(api, upload={"kernel": KERNEL})
    api.db.pools["gpu"] = image_id
    status, body = call(api, "GET", "/api/images")
    image = body["images"][0]
    assert (status, image["state"], image["pools"], image["copies"]) == (200, "uploading", ["gpu"], [])
    assert (body["hosts"], body["discovery_id"]) == ([], None)
    assert image["bytes"] == len(KERNEL + INITRD + ROOT)
    assert image["arches"]["aarch64"]["files"]["kernel"]["uploaded"] == len(KERNEL)
    assert image["arches"]["aarch64"]["files"]["root"] == {"name": "root.squashfs", "size": len(ROOT), "uploaded": 0,
                                                           "sha256": hashlib.sha256(ROOT).hexdigest()}


def test_the_image_routes_need_a_session(api):
    with api.session_transaction() as s:
        s.clear()
    assert call(api, "GET", "/api/images")[0] == 401
    assert put(api, 1, "root", b"x", 0)[0] == 401
