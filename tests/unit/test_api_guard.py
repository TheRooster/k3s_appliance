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
