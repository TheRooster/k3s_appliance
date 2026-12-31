import ast
import json
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from app import bootstrap

NODE = "0b7c6f2e-1111-2222-3333-444455556666"
SETTINGS = {"k3s_server": "https://10.10.0.1:6443", "k3s_token": "K10abc::j9jxc5.0123456789abcdef",
            "internal_cidr": "10.10.0.0/24"}


def context(label=None, pre=None, settings=SETTINGS):
    return bootstrap.build_context(NODE, label, pre or {}, settings, "http://x/inventory/complete",
                                   node_password="pw")


@pytest.mark.parametrize("value", ["a'); import os #", 'x"\n', [1, "two", None], {"k": ["v"]}])
def test_py_filter_round_trips(value):
    assert ast.literal_eval(bootstrap._py(value)) == value


def test_unsafe_label_falls_back_to_the_node_id():
    assert context(label="Bad Name;rm")["hostname"] == "node-0b7c6f2e"
    assert context(label="web1")["hostname"] == "web1"


def test_the_legacy_node_password_is_stable_and_per_node():
    one = bootstrap.legacy_node_password("K10abc::node:secret", NODE)
    assert one == bootstrap.legacy_node_password("K10abc::node:secret", NODE)
    assert one != bootstrap.legacy_node_password("K10abc::node:secret", "other")
    assert context()["node_password"] == "pw"


def test_pods_may_reach_the_api_port_and_the_kubelets_only():
    assert context()["open_ports"] == [6443, 10250]
    assert context()["internal_cidr"] == "10.10.0.0/24"
    assert context(settings=dict(SETTINGS, k3s_server="https://vip"))["open_ports"] == [443, 10250]


class Response:
    def close(self):
        pass


def test_a_join_token_is_a_bootstrap_secret_that_ends(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("bearer\n")
    sent = {}

    def urlopen(req, timeout, context):
        sent.update(url=req.full_url, auth=req.get_header("Authorization"), body=json.loads(req.data))
        return Response()
    monkeypatch.setattr(bootstrap.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(bootstrap.ssl, "create_default_context", lambda cafile: None)
    settings = {"api": "https://127.0.0.1:6443", "api_token_file": str(tmp_path / "token"), "api_ca_file": "ca",
                "agent_token": "K10abc::node:secret"}
    token = bootstrap.join_token(settings, NODE)
    data = sent["body"]["stringData"]
    assert token == "K10abc::%s.%s" % (data["token-id"], data["token-secret"])
    assert "secret" not in token.split("::")[1]
    assert sent["url"] == "https://127.0.0.1:6443/api/v1/namespaces/kube-system/secrets"
    assert sent["auth"] == "Bearer bearer"
    assert sent["body"]["metadata"]["name"] == "bootstrap-token-" + data["token-id"]
    assert sent["body"]["type"] == "bootstrap.kubernetes.io/token"
    assert data["auth-extra-groups"] == "system:bootstrappers:k3s:default-node-token"
    ends = datetime.strptime(data["expiration"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert timedelta(minutes=14) < ends - datetime.now(timezone.utc) <= timedelta(minutes=15)
    assert len(data["token-id"]) == 6 and len(data["token-secret"]) == 16
    assert bootstrap.join_token(dict(settings, agent_token="plain"), NODE).count("::") == 0


def test_a_join_token_the_api_refuses_makes_the_script_unavailable(tmp_path, monkeypatch):
    def urlopen(req, timeout, context):
        raise OSError("HTTP Error 403: Forbidden")
    monkeypatch.setattr(bootstrap.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(bootstrap.ssl, "create_default_context", lambda cafile: None)
    (tmp_path / "token").write_text("bearer")
    with pytest.raises(bootstrap.Unavailable, match="403"):
        bootstrap.join_token({"api": "https://x", "api_token_file": str(tmp_path / "token"), "api_ca_file": "ca"},
                             NODE)


def test_unsafe_disk_name_is_refused():
    with pytest.raises(bootstrap.Unavailable):
        context(pre={"mounts": [{"disk": "sda;reboot"}]})


def test_missing_join_settings_are_refused():
    with pytest.raises(bootstrap.Unavailable):
        context(settings={})
    with pytest.raises(bootstrap.Unavailable):
        bootstrap.build_context(NODE, None, {}, SETTINGS, "http://x")


def test_boot_labels_carry_the_node_id_and_the_pool_labels_and_no_pool_key():
    # node-sync sets the pool key, which a kubelet may not set.
    labels = bootstrap.build_context(NODE, "web1", {}, SETTINGS, "http://x", "rack",
                                     {"rack": "a1"}, "pw")["labels"]
    assert labels == {"appliance/node-id": NODE, "rack": "a1"}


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
