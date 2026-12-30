"""Grants: what covers what, the hold rule for granting, the checks of a grant from the API, and the kind check of
app manifests."""
import pytest
from app import apps, create_app, permissions
from flask import g

ALL = ("*", "*", "*")
CM = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n"
CRB = ("apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\nmetadata: {name: b}\n"
       "roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: cluster-admin}\n")
GADGET = "apiVersion: x/v1\nkind: Gadget\nmetadata: {name: c}\n"


@pytest.mark.parametrize("grants,ask,want", [
    ({ALL}, ("Pool", "write", "gpu"), True),
    ({("Pool", "write", "*")}, ("Pool", "write", "gpu"), True),
    ({("Pool", "write", "gpu")}, ("Pool", "write", "gpu"), True),
    ({("Pool", "write", "gpu")}, ("Pool", "write", "rack"), False),
    ({("Pool", "write", "gpu")}, ("Pool", "write", None), True),
    ({("Pool", "write", "gpu")}, ("Pool", "write", "*"), False),
    ({("Pool", "read", "*")}, ("Pool", "write", "gpu"), False),
    ({("Pool", "*", "*")}, ("Pool", "delete", "gpu"), True),
    ({("App", "write", "*")}, ("App.Secret", "write", "shop"), False),
    (set(), ("Pool", "read", None), False),
])
def test_a_grant_covers_its_object_action_and_scope(grants, ask, want):
    assert permissions.covers(grants, *ask) is want


def test_holding_needs_each_grant_as_wide_as_it_is():
    mine = {("Pool", "write", "gpu"), ("App", "read", "*")}
    assert permissions.holds_all(mine, {("Pool", "write", "gpu"), ("App", "read", "shop")})
    assert not permissions.holds_all(mine, {("Pool", "write", "*")})
    assert not permissions.holds_all(mine, {ALL})
    assert permissions.holds_all({ALL}, {ALL, ("Pool", "write", "*")})


@pytest.mark.parametrize("item,message", [
    ({"object": "Nope", "action": "read"}, "unknown object"),
    ({"object": "Audit", "action": "write"}, "Audit has the actions read"),
    ({"object": "User", "action": "read", "scope": "alice"}, "User has no scope"),
    ({"object": "Pool", "action": "read", "scope": ""}, "scope is"),
    ("Pool", "a permission is an object"),
])
def test_a_bad_grant_is_refused(item, message):
    with pytest.raises(ValueError, match=message):
        permissions.check_grant(item)


def test_a_good_grant_defaults_to_every_scope():
    assert permissions.check_grant({"object": "Pool", "action": "write"}) == ("Pool", "write", "*")
    assert permissions.check_grant({"object": "App.Secret", "action": "read", "scope": "shop"}) == \
        ("App.Secret", "read", "shop")


def test_unknown_kinds_are_app_other():
    assert permissions.kind_object("Deployment") == "App.Deployment"
    assert permissions.kind_object("Gadget") == "App.Other"


def test_the_catalogue_names_every_object_once():
    names = [o["object"] for o in permissions.catalogue()]
    assert len(names) == len(set(names)) and "App.ClusterRoleBinding" in names and "App.Other" in names


@pytest.fixture
def app_ctx(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    with create_app().test_request_context():
        yield


def test_a_manifest_needs_the_permission_of_each_kind_in_its_namespace(app_ctx):
    g.grants = frozenset({("App.ConfigMap", "write", "shop"), ("App.ClusterRoleBinding", "write", "lab")})
    apps.check_kinds("shop", "write", CM)
    with pytest.raises(permissions.Denied, match="write App.ClusterRoleBinding in shop"):
        apps.check_kinds("shop", "write", CM + "---\n" + CRB)
    with pytest.raises(permissions.Denied, match="App.Other"):
        apps.check_kinds("shop", "write", GADGET)
    with pytest.raises(permissions.Denied, match="App.ConfigMap in lab"):
        apps.check_kinds("lab", "write", CM)


def test_the_replaced_text_counts_too(app_ctx):
    g.grants = frozenset({("App.ConfigMap", "write", "*")})
    with pytest.raises(permissions.Denied, match="ClusterRoleBinding"):
        apps.check_kinds("shop", "write", CM, CRB)
