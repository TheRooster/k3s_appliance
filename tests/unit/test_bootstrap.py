import ast

import pytest

from app import bootstrap

NODE = "0b7c6f2e-1111-2222-3333-444455556666"
SETTINGS = {"k3s_server": "https://10.10.0.1:6443", "k3s_token": "secret"}


def context(label=None, pre=None, settings=SETTINGS):
    return bootstrap.build_context(NODE, label, pre or {"os": "alpine"}, settings, "http://x/inventory/complete")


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
        context(pre={"os": "alpine", "mounts": [{"disk": "sda;reboot"}]})


def test_missing_join_settings_are_refused():
    with pytest.raises(bootstrap.Unavailable):
        context(settings={})
