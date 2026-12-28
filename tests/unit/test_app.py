from app import create_app
from flask import request


def test_only_requests_with_the_proxy_secret_reach_a_route(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    client = create_app().test_client()
    assert client.post("/api/logout").status_code == 404
    assert client.post("/api/logout", headers={"X-Appliance-Proxy": "wrong"}).status_code == 404
    assert client.post("/api/logout", headers={"X-Appliance-Proxy": "s3cret"}).status_code != 404


def test_ui_pages_and_their_files_are_served(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    client = create_app().test_client()
    proxy = {"X-Appliance-Proxy": "s3cret"}
    for path in ("/ui/", "/ui/apps/", "/ui/pools/", "/ui/nodes/", "/ui/images/", "/ui/ui.css", "/ui/common.js",
                 "/ui/dashboard.js", "/ui/images.js", "/ui/node/", "/ui/node.js", "/ui/preconfig.js",
                 "/ui/admin/", "/ui/admin.js",
                 "/ui/apps.js", "/ui/pools.js", "/ui/nodes.js"):
        assert client.get(path, headers=proxy).status_code == 200, path
    assert "frame-ancestors 'none'" in client.get("/ui/", headers=proxy).headers["Content-Security-Policy"]
    assert client.get("/ui/ui.js", headers=proxy).status_code == 404


def test_status_needs_a_session(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    client = create_app().test_client()
    for path in ("/api/status", "/api/load-balancers", "/api/ssh-keys"):
        assert client.get(path, headers={"X-Appliance-Proxy": "s3cret"}).status_code == 401


def test_only_the_apps_routes_take_a_large_body(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    app = create_app()
    for path, limit in (("/api/apps", 1024 * 1024), ("/api/apps/a/manifests/b", 1024 * 1024), ("/api/login", 65536)):
        with app.test_request_context(path):
            assert request.max_content_length == limit
