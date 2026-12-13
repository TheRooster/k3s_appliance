import os

from reconciler import manifest_sync


def names(directory):
    return sorted(os.listdir(directory))


def test_new_manifests_are_written_and_listed(tmp_path):
    written, removed = manifest_sync.sync_dir(str(tmp_path), {"web": "a: 1\n", "db": "b: 2\n"})
    assert written == ["db", "web"] and removed == []
    assert names(tmp_path) == ["appliance-manifest-db.yaml", "appliance-manifest-web.yaml"]
    assert (tmp_path / "appliance-manifest-web.yaml").read_text() == "a: 1\n"


def test_an_unchanged_file_is_left_alone(tmp_path):
    manifest_sync.sync_dir(str(tmp_path), {"web": "a: 1\n"})
    path = tmp_path / "appliance-manifest-web.yaml"
    os.utime(path, (1, 1))
    assert manifest_sync.sync_dir(str(tmp_path), {"web": "a: 1\n"}) == ([], [])
    assert os.stat(path).st_mtime == 1


def test_a_changed_manifest_is_rewritten(tmp_path):
    manifest_sync.sync_dir(str(tmp_path), {"web": "a: 1\n"})
    assert manifest_sync.sync_dir(str(tmp_path), {"web": "a: 2\n"}) == (["web"], [])
    assert (tmp_path / "appliance-manifest-web.yaml").read_text() == "a: 2\n"


def test_a_manifest_that_is_gone_loses_its_file(tmp_path):
    manifest_sync.sync_dir(str(tmp_path), {"web": "a: 1\n", "db": "b: 2\n"})
    assert manifest_sync.sync_dir(str(tmp_path), {"db": "b: 2\n"}) == ([], ["web"])
    assert names(tmp_path) == ["appliance-manifest-db.yaml"]


def test_files_the_appliance_did_not_write_stay(tmp_path):
    for other in ("traefik.yaml", "appliance-manifest-.yaml", "appliance-manifest-Web.yaml", "coredns.yaml.skip",
                  "appliance-manifest-web.yaml.bak"):
        (tmp_path / other).write_text("x")
    assert manifest_sync.sync_dir(str(tmp_path), {}) == ([], [])
    assert len(names(tmp_path)) == 5


def test_no_temporary_file_stays(tmp_path):
    manifest_sync.sync_dir(str(tmp_path), {"web": "a: 1\n"})
    assert not [n for n in names(tmp_path) if n.endswith(".tmp")]
