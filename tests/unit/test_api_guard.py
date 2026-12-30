import pytest
from app import create_app

PROXY = {"X-Appliance-Proxy": "s3cret"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    app = create_app()
    # A route added with no check of its own.
    app.add_url_rule("/api/new/thing", "thing", lambda: "reached", methods=["GET", "POST"])
    return app.test_client()


def post(client, path, **headers):
    return client.post(path, base_url="http://vip:8443", headers=dict(PROXY, **headers)).status_code


@pytest.mark.parametrize("headers", [{}, {"Sec-Fetch-Site": "same-site"}, {"Origin": "https://vip:9999"},
                                     {"Origin": "http://vip:8443"}])
def test_post_from_another_origin_is_refused(client, headers):
    for path in ("/api/login", "/api/logout", "/api/new/thing"):
        assert post(client, path, **headers) == 403


@pytest.mark.parametrize("headers", [{"Sec-Fetch-Site": "same-origin"}, {"Origin": "https://vip:8443"}])
def test_post_from_this_origin_needs_a_session(client, headers):
    assert post(client, "/api/new/thing", **headers) == 401
    assert post(client, "/api/login", **headers) == 400


def test_a_new_api_route_needs_a_session(client):
    assert client.get("/api/new/thing", headers=PROXY).status_code == 401


@pytest.mark.parametrize("path", ["/inventory/heartbeat", "/admin-join/request"])
def test_worker_routes_refuse_the_external_listener(client, path):
    assert post(client, path, **{"X-Appliance-Listener": "external"}) == 404


# Every route under /api and the permission it declares. A new route must be added here, so its permission is a
# decision. (None, None): every signed-in user.
DECLARED = {
    "api.logout": (None, None), "api.me": (None, None), "api.not_found": (None, None),
    "users.change_password": (None, None), "roles.catalogue": (None, None),
    "users.list_users": ("User", "read"), "users.add_user": ("User", "write"), "users.set_roles": ("User", "write"),
    "users.delete_user": ("User", "delete"),
    "roles.list_roles": ("Role", "read"), "roles.create_role": ("Role", "write"), "roles.edit_role": ("Role", "write"),
    "roles.delete_role": ("Role", "delete"),
    "namespaces.list_namespaces": ("Namespace", "read"), "namespaces.create_namespace": ("Namespace", "write"),
    "namespaces.delete_namespace": ("Namespace", "delete"),
    "tls.get_tls": ("Certificate", "read"),
    "tls.upload_certificate": ("Certificate", "write"),
    "tls.set_acme": ("Certificate", "write"),
    "tls.renew": ("Certificate", "write"),
    "tls.use_self_signed": ("Certificate", "write"),
    "apps.list_apps": ("App", "read"), "apps.create_app": ("App", "write"), "apps.delete_app": ("App", "delete"),
    "apps.deploy_app": ("App", "write"), "apps.set_order": ("App", "write"), "apps.get_manifest": ("App", "read"),
    "apps.put_manifest": ("App", "write"), "apps.delete_manifest": ("App", "write"),
    "nodes.list_nodes": ("Node", "read"), "nodes.get_node": ("Node", "read"), "nodes.suggest_mounts": ("Node", "read"),
    "nodes.set_pre_config": ("Node", "write"), "nodes.assign_pool": ("Node", "write"),
    "nodes.reboot": ("Node", "write"),
    "nodes.deprovision": ("Node", "delete"),
    "pools.list_pools": ("Pool", "read"), "pools.create_pool": ("Pool", "write"), "pools.edit_pool": ("Pool", "write"),
    "pools.delete_pool": ("Pool", "delete"), "pools.assign_image": ("Pool", "write"),
    "images.list_images": ("Image", "read"), "images.create_image": ("Image", "write"),
    "images.upload_chunk": ("Image", "write"), "images.finish_image": ("Image", "write"),
    "images.delete_image": ("Image", "delete"),
    "sshkeys.list_keys": ("SSHKey", "read"), "sshkeys.add_key": ("SSHKey", "write"),
    "sshkeys.delete_key": ("SSHKey", "delete"),
    "admin_nodes.list_admin_nodes": ("AdminNode", "read"), "admin_nodes.get_admin_node": ("AdminNode", "read"),
    "admin_nodes.cleanup_join": ("AdminNode", "write"), "admin_nodes.remove_admin_node": ("AdminNode", "delete"),
    "admin_nodes.issue_join": ("AdminNode", "write"), "admin_nodes.confirm_join": ("AdminNode", "write"),
    "audit.list_audit": ("Audit", "read"), "status.status": ("Status", "read"),
    "loadbalancers.list_load_balancers": ("LoadBalancer", "read"),
}


def test_every_api_route_declares_the_permission_listed_here(client):
    from app import permissions
    app = client.application
    found = {}
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith("/api/") and rule.endpoint not in ("api.login", "thing"):
            found[rule.endpoint] = getattr(app.view_functions[rule.endpoint], "permission", ("*", "*"))
    assert found == DECLARED
    for obj, action in found.values():
        assert obj is None or action in permissions.OBJECTS[obj][0]


def signed_in(client, monkeypatch, grants):
    from app import auth
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, frozenset(grants)))
    with client.session_transaction() as s:
        s["user"] = "alice"


SAME = dict(PROXY, **{"Sec-Fetch-Site": "same-origin"})


@pytest.mark.parametrize("grants,method,path,status", [
    ({("Pool", "read", "*")}, "POST", "/api/pools", 403),
    ({("App", "write", "*")}, "POST", "/api/pools", 403),
    ({("Pool", "write", "gpu")}, "POST", "/api/ssh-keys", 403),
    ({("Pool", "read", "*")}, "POST", "/api/new/thing", 403),
    ({("*", "*", "*")}, "POST", "/api/new/thing", 200),
    (set(), "POST", "/api/logout", 200),
    (set(), "GET", "/api/pools", 403),
])
def test_the_declared_permission_is_checked_before_the_route_runs(client, monkeypatch, grants, method, path, status):
    signed_in(client, monkeypatch, grants)
    from app import auth
    monkeypatch.setattr(auth, "get_db", lambda: _NoDb())
    monkeypatch.setitem(client.application.view_functions, "api.logout", _out)
    assert client.open(path, method=method, headers=SAME).status_code == status


def _out():
    return "out"


_out.permission = (None, None)


def test_a_new_route_without_a_declaration_needs_everything(client, monkeypatch):
    signed_in(client, monkeypatch, {("Pool", "read", "*"), ("App", "write", "*")})
    assert client.get("/api/new/thing", headers=PROXY).status_code == 403
    signed_in(client, monkeypatch, {("*", "*", "*")})
    assert client.get("/api/new/thing", headers=PROXY).status_code == 200


class _NoDb:
    def __enter__(self):
        raise AssertionError("the route ran")
