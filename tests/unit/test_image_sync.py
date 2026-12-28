"""image_sync (specs/worker-images-plan.md, step 6): pull from a peer, check sums, remove orphans."""
import functools
import hashlib
import http.server
import os
import threading

import pytest

from reconciler import image_sync

KERNEL, ROOT = b"kernel" * 100, b"root" * 1000


def entry(**data):
    return {"files": {role: name for role, (name, _) in data.items()},
            "size": {role: len(body) for role, (_, body) in data.items()},
            "sha256": {role: hashlib.sha256(body).hexdigest() for role, (_, body) in data.items()}}


ARCHES = {"aarch64": entry(kernel=("vmlinuz", KERNEL), root=("root.squashfs", ROOT))}


@pytest.fixture
def peer(tmp_path):
    """The internal nginx of another admin node: serves tmp_path/peer as /ipxe/. Returns (address, images dir)."""
    root = tmp_path / "peer"
    (root / "ipxe" / "images").mkdir(parents=True)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *args: None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield "127.0.0.1:%d" % server.server_port, root / "ipxe" / "images"
    server.shutdown()


def place(images, files, name="debian13", version=1, arch="aarch64"):
    directory = images / name / str(version) / arch
    directory.mkdir(parents=True, exist_ok=True)
    for file_name, body in files.items():
        (directory / file_name).write_bytes(body)


@pytest.fixture
def local(tmp_path):
    images = tmp_path / "local"
    (images / ".staging").mkdir(parents=True)
    return images


def test_missing_files_come_from_a_peer_and_are_served_mode_644(peer, local):
    address, theirs = peer
    place(theirs, {"vmlinuz": KERNEL, "root.squashfs": ROOT})
    assert image_sync.copy_version(str(local), 4, "debian13", 1, ARCHES, [address]) is None
    got = local / "debian13" / "1" / "aarch64"
    assert (got / "root.squashfs").read_bytes() == ROOT
    assert oct(os.stat(got / "vmlinuz").st_mode & 0o777) == "0o644"
    assert os.listdir(local / ".staging") == []


def test_a_file_that_matches_already_is_not_fetched(peer, local):
    address, theirs = peer
    place(theirs, {"root.squashfs": ROOT})
    place(local, {"vmlinuz": KERNEL})
    assert image_sync.copy_version(str(local), 4, "debian13", 1, ARCHES, [address]) is None


def test_a_copy_with_the_wrong_sum_is_refused_and_the_next_peer_is_tried(peer, local):
    address, theirs = peer
    place(theirs, {"vmlinuz": KERNEL, "root.squashfs": b"x" * len(ROOT)})
    problem = image_sync.copy_version(str(local), 4, "debian13", 1, ARCHES, ["127.0.0.1:9", address])
    assert problem.startswith("aarch64 root.squashfs has sha256 ")
    assert not (local / "debian13" / "1" / "aarch64" / "root.squashfs").exists()
    assert os.listdir(local / ".staging") == []


def test_a_version_with_no_peer_names_the_file(local):
    assert image_sync.copy_version(str(local), 4, "debian13", 1, ARCHES, []) == \
        "no other admin node has aarch64 vmlinuz"


def test_orphans_go_only_after_the_grace_period(local):
    place(local, {"vmlinuz": KERNEL}, version=1)
    place(local, {"vmlinuz": KERNEL}, version=2)
    place(local, {"vmlinuz": KERNEL}, name="alpine", version=1)
    old = os.path.getmtime(local / "debian13" / "1")
    image_sync.remove_orphans(str(local), {("alpine", "1"), ("debian13", "2")}, old + 60)
    assert (local / "debian13" / "1").exists()
    image_sync.remove_orphans(str(local), {("alpine", "1"), ("debian13", "2")}, old + image_sync.GRACE_SECONDS + 1)
    assert sorted(os.listdir(local / "debian13")) == ["2"]
    assert (local / "alpine" / "1").exists() and (local / ".staging").exists()
