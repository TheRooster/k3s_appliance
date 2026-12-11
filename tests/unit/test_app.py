from app import create_app


def test_only_requests_with_the_proxy_secret_reach_a_route(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    client = create_app().test_client()
    assert client.post("/api/logout").status_code == 404
    assert client.post("/api/logout", headers={"X-Appliance-Proxy": "wrong"}).status_code == 404
    assert client.post("/api/logout", headers={"X-Appliance-Proxy": "s3cret"}).status_code != 404
