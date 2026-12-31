"""The join service side of namespaces: an app's namespace is created before the server side dry run, and
delete_namespace deletes the cluster namespace, then the row, only when no app uses it."""
import json

import pytest
import yaml

from reconciler.admin_join import ops
from reconciler.admin_join.errors import OpFailed

CM = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n"


@pytest.fixture
def kubectl(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "kubectl_result", lambda *args, **kw: calls.append((args, kw.get("stdin"))) or (0, ""))
    monkeypatch.setattr(ops, "set_op", lambda *args, **kw: None)
    return calls


AS = ("--as", "system:serviceaccount:kube-system:appliance-app-applier")


def test_the_namespace_comes_first_and_the_objects_apply_as_the_applier(kubectl):
    rendered, error = ops._dry_run_and_apply(None, 1, "web/cfg", CM, None, "web", "shop")
    assert error is None and "namespace: shop" in rendered
    assert [c[0] for c in kubectl] == [("apply", "-f", "-"), ("apply", "--dry-run=server") + AS + ("-f", "-"),
                                       ("apply",) + AS + ("-f", "-")]
    ns, binding = yaml.safe_load_all(kubectl[0][1])
    assert ns["metadata"] == {"name": "shop", "labels": {"pod-security.kubernetes.io/enforce": "baseline",
                                                         "appliance/app-namespace": "true"}}
    assert binding["kind"] == "RoleBinding" and binding["metadata"]["namespace"] == "shop"
    assert binding["roleRef"]["name"] == "appliance-app-namespace"
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "appliance-app-applier",
                                    "namespace": "kube-system"}]


PV = "apiVersion: v1\nkind: PersistentVolume\nmetadata: {name: pv}\nspec: {nfs: {server: nas, path: /x}}\n"


def test_a_persistent_volume_applies_as_cluster_admin_first_and_the_rest_as_the_applier(kubectl):
    rendered, error = ops._dry_run_and_apply(None, 1, "web/data", PV + "---\n" + CM, None, "web", "shop")
    assert error is None
    applies = [(c[0], [d["kind"] for d in yaml.safe_load_all(c[1])]) for c in kubectl[1:]]
    assert applies == [(("apply", "--dry-run=server", "-f", "-"), ["PersistentVolume"]),
                       (("apply", "--dry-run=server") + AS + ("-f", "-"), ["ConfigMap"]),
                       (("apply", "-f", "-"), ["PersistentVolume"]),
                       (("apply",) + AS + ("-f", "-"), ["ConfigMap"])]


def test_a_delete_goes_as_the_applier_first_and_the_persistent_volumes_last(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "kubectl_result", lambda *args, **kw: calls.append(args) or (0, ""))
    assert ops._kubectl_split("delete", ("--ignore-not-found",), PV + "---\n" + CM, pv_first=False) == (0, "")
    assert calls == [("delete", "--ignore-not-found") + AS + ("-f", "-"), ("delete", "--ignore-not-found", "-f", "-")]


def test_a_failed_part_stops_the_split(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "kubectl_result", lambda *args, **kw: calls.append(args) or (1, "denied"))
    assert ops._kubectl_split("apply", (), PV + "---\n" + CM, pv_first=True) == (1, "denied")
    assert len(calls) == 1


CRD = """apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: widgets.example.com}
spec:
  group: example.com
  scope: Namespaced
  names: {plural: widgets, kind: Widget}
  versions: [{name: v1, served: true, storage: true, schema: {openAPIV3Schema: {type: object}}}]
"""


def apiservices(*items):
    return json.dumps({"items": [{"metadata": {"labels": {"kube-aggregator.kubernetes.io/automanaged": label}
                                               if label else {}}, "spec": {"group": group}}
                                 for group, label in items]})


def test_a_crd_gives_the_applier_its_custom_resources_before_the_dry_run(monkeypatch):
    calls = []

    def run(*args, **kw):
        calls.append((args, kw.get("stdin")))
        return (0, apiservices(("apps", "onstart"))) if args[:2] == ("get", "apiservices") else (0, "")
    monkeypatch.setattr(ops, "kubectl_result", run)
    monkeypatch.setattr(ops, "set_op", lambda *args, **kw: None)
    rendered, error = ops._dry_run_and_apply(None, 1, "op/crd", CRD, None, "op", "shop")
    assert error is None
    grant = yaml.safe_load(calls[2][1])
    assert calls[2][0] == ("apply", "-f", "-") and grant["metadata"]["name"] == "appliance-app-crd-widgets.example.com"
    assert grant["metadata"]["labels"] == {"appliance/app-applier": "true"}
    assert grant["rules"] == [{"apiGroups": ["example.com"], "verbs": ["*"], "resources": [
        "widgets", "widgets/status", "widgets/scale", "widgets/finalizers"]}]
    assert calls[3][0][:2] == ("apply", "--dry-run=server")


@pytest.mark.parametrize("label", ["onstart", None])
def test_a_crd_in_a_group_the_cluster_serves_otherwise_is_refused(monkeypatch, label):
    calls = []

    def run(*args, **kw):
        calls.append(args)
        return (0, apiservices(("example.com", label))) if args[:2] == ("get", "apiservices") else (0, "")
    monkeypatch.setattr(ops, "kubectl_result", run)
    monkeypatch.setattr(ops, "set_op", lambda *args, **kw: None)
    rendered, error = ops._dry_run_and_apply(None, 1, "op/crd", CRD, None, "op", "shop")
    assert rendered is None and "already serves" in error
    assert not any("--dry-run=server" in c for c in calls)


def test_a_group_that_only_crds_serve_is_accepted(monkeypatch):
    monkeypatch.setattr(ops, "kubectl_result", lambda *args, **kw: (0, apiservices(("example.com", "true"))))
    roles, error = ops._crd_grants(CRD)
    assert error is None and "widgets.example.com" in roles


def test_a_manifest_without_crds_reads_no_api_groups(monkeypatch):
    monkeypatch.setattr(ops, "kubectl_result", lambda *args, **kw: pytest.fail("kubectl called"))
    assert ops._crd_grants(CM) == (None, None)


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
