"""The namespaces API: names, scope, the built-in default, and a delete that waits for the apps to go."""
from datetime import datetime, timezone

import psycopg2.errors
import pytest
from app import audit, auth, create_app, namespaces

HEADERS = {"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin"}
AT = datetime(2026, 12, 30, tzinfo=timezone.utc)


class NamespacesDb:
    def __init__(self):
        self.rows = {"default": True, "shop": False, "lab": False}
        self.apps = {"shop": ["web"]}
        self.ops, self.result = [], None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        self.result = None
        if sql.startswith("SELECT n.name, n.builtin"):
            self.result = [(n, b, "install", AT, self.apps.get(n, []), False) for n, b in sorted(self.rows.items())]
        elif sql.startswith("INSERT INTO namespaces"):
            if args[0] in self.rows:
                raise psycopg2.errors.UniqueViolation()
            self.rows[args[0]] = False
        elif sql.startswith("SELECT builtin FROM namespaces"):
            self.result = [(self.rows[args[0]],)] if args[0] in self.rows else []
        elif sql.startswith("SELECT string_agg(name"):
            self.result = [(", ".join(self.apps.get(args[0], [])) or None,)]
        elif sql.startswith("INSERT INTO node_ops"):
            self.ops.append(args[:2])
            self.result = [(len(self.ops),)]
        elif sql.startswith("SELECT pg_notify") or sql.startswith("INSERT INTO audit_log"):
            pass
        else:
            raise AssertionError("unexpected SQL: " + sql)

    def fetchone(self):
        return self.result.pop(0) if self.result else None

    def fetchall(self):
        return self.result


@pytest.fixture
def db():
    return NamespacesDb()


@pytest.fixture
def mine():
    return {"grants": frozenset({("*", "*", "*")})}


@pytest.fixture
def client(monkeypatch, db, mine):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    for module in (namespaces, audit):
        monkeypatch.setattr(module, "get_db", lambda: db)
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, mine["grants"]))
    c = create_app().test_client()
    with c.session_transaction() as s:
        s["user"] = "alice"
    return c


def test_the_list_holds_only_the_namespaces_the_user_reads(client, mine):
    mine["grants"] = frozenset({("Namespace", "read", "shop")})
    out = client.get("/api/namespaces", headers=HEADERS).get_json()["namespaces"]
    assert [(n["name"], n["apps"]) for n in out] == [("shop", ["web"])]


@pytest.mark.parametrize("name,status", [("tools", 201), ("shop", 409), ("kube-system", 400), ("kube-x", 400),
                                         ("Bad", 400), ("-a", 400), ("a" * 64, 400), (5, 400)])
def test_names_follow_kubernetes_and_kube_is_reserved(client, name, status):
    assert client.post("/api/namespaces", headers=HEADERS, json={"name": name}).status_code == status


def test_a_namespace_permission_has_the_name_as_scope(client, db, mine):
    mine["grants"] = frozenset({("Namespace", "write", "tools"), ("Namespace", "read", "*")})
    assert client.post("/api/namespaces", headers=HEADERS, json={"name": "other"}).status_code == 403
    assert client.post("/api/namespaces", headers=HEADERS, json={"name": "tools"}).status_code == 201
    assert client.delete("/api/namespaces/lab", headers=HEADERS).status_code == 403


def test_a_delete_waits_for_the_apps_and_spares_default(client, db):
    assert client.delete("/api/namespaces/shop", headers=HEADERS).status_code == 409
    assert client.delete("/api/namespaces/default", headers=HEADERS).status_code == 400
    assert client.delete("/api/namespaces/nope", headers=HEADERS).status_code == 404
    r = client.delete("/api/namespaces/lab", headers=HEADERS)
    assert r.status_code == 202 and db.ops == [("delete_namespace", "namespace:lab")]
