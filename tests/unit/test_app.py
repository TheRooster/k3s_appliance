from app import create_app


def test_only_requests_with_the_proxy_secret_reach_a_route(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    client = create_app().test_client()
    assert client.post("/api/logout").status_code == 404
    assert client.post("/api/logout", headers={"X-Appliance-Proxy": "wrong"}).status_code == 404
    assert client.post("/api/logout", headers={"X-Appliance-Proxy": "s3cret"}).status_code != 404
