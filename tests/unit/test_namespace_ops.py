"""The join service side of namespaces: an app's namespace is created before the server side dry run, and
delete_namespace deletes the cluster namespace, then the row, only when no app uses it."""
import pytest

from reconciler.admin_join import ops
from reconciler.admin_join.errors import OpFailed

CM = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n"


@pytest.fixture
def kubectl(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "kubectl_result", lambda *args, **kw: calls.append((args, kw.get("stdin"))) or (0, ""))
    monkeypatch.setattr(ops, "set_op", lambda *args, **kw: None)
    return calls


def test_the_namespace_comes_first_and_every_object_gets_a_server_dry_run(kubectl):
    rendered, error = ops._dry_run_and_apply(None, 1, "web/cfg", CM, None, "web", "shop")
    assert error is None and "namespace: shop" in rendered
    assert [c[0] for c in kubectl] == [("apply", "-f", "-"), ("apply", "--dry-run=server", "-f", "-"),
                                       ("apply", "-f", "-")]
    assert "kind: Namespace" in kubectl[0][1] and "name: shop" in kubectl[0][1]


def test_a_manifest_for_another_namespace_never_reaches_kubectl(kubectl):
    rendered, error = ops._dry_run_and_apply(None, 1, "web/cfg", CM.replace("{name: a}", "{name: a, namespace: x}"),
                                             None, "web", "shop")
    assert rendered is None and "go in namespace shop" in error and kubectl == []


class Db:
    def __init__(self, builtin, apps):
        self.builtin, self.apps, self.deleted, self.result = builtin, apps, [], None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        if sql.startswith("SELECT builtin"):
            self.result = None if self.builtin is None else (self.builtin,)
        elif sql.startswith("SELECT string_agg"):
            self.result = (self.apps,)
        elif sql.startswith("DELETE FROM namespaces"):
            self.deleted.append(args[0])

    def fetchone(self):
        return self.result


def test_delete_namespace_deletes_the_cluster_namespace_then_the_row(kubectl):
    db = Db(False, None)
    assert ops.delete_namespace(db, "admin1", 1, "namespace:lab", False) == "namespace lab deleted"
    assert kubectl[0][0][:3] == ("delete", "namespace", "lab") and db.deleted == ["lab"]


@pytest.mark.parametrize("builtin,apps,message", [(True, None, "built in"), (False, "web", "used by the apps web")])
def test_delete_namespace_refuses_default_and_a_namespace_with_apps(kubectl, builtin, apps, message):
    with pytest.raises(OpFailed, match=message):
        ops.delete_namespace(Db(builtin, apps), "admin1", 1, "namespace:lab", False)
    assert kubectl == []
