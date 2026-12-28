import ast
import pathlib

import pytest

from app import bootstrap

NODE = "0b7c6f2e-1111-2222-3333-444455556666"
SETTINGS = {"k3s_server": "https://10.10.0.1:6443", "k3s_token": "secret"}


def context(label=None, pre=None, settings=SETTINGS):
    return bootstrap.build_context(NODE, label, pre or {}, settings, "http://x/inventory/complete")


@pytest.mark.parametrize("value", ["a'); import os #", 'x"\n', [1, "two", None], {"k": ["v"]}])
def test_py_filter_round_trips(value):
    assert ast.literal_eval(bootstrap._py(value)) == value


def test_unsafe_label_falls_back_to_the_node_id():
    assert context(label="Bad Name;rm")["hostname"] == "node-0b7c6f2e"
    assert context(label="web1")["hostname"] == "web1"


def test_node_password_is_stable():
    assert context()["node_password"] == context()["node_password"]


def test_unsafe_disk_name_is_refused():
    with pytest.raises(bootstrap.Unavailable):
        context(pre={"mounts": [{"disk": "sda;reboot"}]})


def test_missing_join_settings_are_refused():
    with pytest.raises(bootstrap.Unavailable):
        context(settings={})


def test_boot_labels_carry_the_node_id_the_pool_and_the_pool_labels():
    labels = bootstrap.build_context(NODE, "web1", {}, SETTINGS, "http://x", "rack",
                                     {"rack": "a1"})["labels"]
    assert labels == {"appliance/node-id": NODE, "appliance/pool": "rack", "rack": "a1"}


def test_disk_identifiers_are_accepted_and_shell_text_is_not():
    for disk in ("uuid:1b4e-28ba", "serial:WD_123", "wwn:naa.5000c500"):
        context(pre={"mounts": [{"disk": disk}]})
    with pytest.raises(bootstrap.Unavailable):
        context(pre={"mounts": [{"disk": "uuid:x;reboot"}]})


def library_dir(tmp_path, *names):
    for name in names:
        (tmp_path / name).write_text("# %s\n" % name)
    return str(tmp_path)


def test_library_puts_common_ops_first_and_every_adapter_after_it(tmp_path):
    text = bootstrap._library(library_dir(tmp_path, "systemd_ops.py", "common_ops.py", "openrc_ops.py", "notes.txt"))
    assert text.index("# common_ops.py") < text.index("# openrc_ops.py") < text.index("# systemd_ops.py")
    assert "notes.txt" not in text


def test_shipped_library_compiles_as_one_script():
    lib = str(pathlib.Path(__file__).parents[2] / "templates" / "bootstrap")
    compile(bootstrap._library(lib), "worker_ops", "exec")


@pytest.mark.parametrize("present", [("openrc_ops.py",), ("common_ops.py",), ()])
def test_a_library_without_common_ops_or_without_an_adapter_is_refused(tmp_path, present):
    with pytest.raises(bootstrap.Unavailable, match="operation library is incomplete"):
        bootstrap._library(library_dir(tmp_path, *present))
