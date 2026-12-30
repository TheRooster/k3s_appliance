"""The roles API: list, create, edit and delete roles, with the rule that a user grants or takes away only what they
hold, and the fixed built-in admin."""
import psycopg2.errors
import pytest
from app import audit, auth, create_app, roles

HEADERS = {"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin"}
ALL = ("*", "*", "*")


class RolesDb:
    def __init__(self):
        self.roles = {"admin": ["", True], "apps": ["apps", False]}
        self.grants = {"admin": {ALL}, "apps": {("App", "write", "*")}}
        self.result = None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def executemany(self, sql, rows):
        for row in rows:
            self.execute(sql, row)

    def execute(self, sql, args=()):
        self.result = None
        if sql.startswith("SELECT r.name, r.description"):
            self.result = [(n, d, b, 0) for n, (d, b) in sorted(self.roles.items())]
        elif sql.startswith("SELECT role, object, action, scope FROM role_permissions"):
            self.result = [(r, *x) for r, gs in self.grants.items() for x in sorted(gs)]
        elif sql.startswith("INSERT INTO roles"):
            if args[0] in self.roles:
                raise psycopg2.errors.UniqueViolation()
            self.roles[args[0]] = [args[1], False]
        elif sql.startswith("DELETE FROM role_permissions WHERE role"):
            self.grants[args[0]] = set()
        elif sql.startswith("INSERT INTO role_permissions"):
            self.grants.setdefault(args[0], set()).add(tuple(args[1:]))
        elif sql.startswith("SELECT builtin FROM roles"):
            self.result = [(self.roles[args[0]][1],)] if args[0] in self.roles else []
        elif sql.startswith("SELECT object, action, scope FROM role_permissions WHERE role = %s"):
            self.result = sorted(self.grants.get(args[0], ()))
        elif sql.startswith("UPDATE roles SET description"):
            self.roles[args[1]][0] = args[0]
        elif sql.startswith("DELETE FROM roles"):
            self.roles.pop(args[0])
            self.grants.pop(args[0], None)
        elif sql.startswith("INSERT INTO audit_log"):
            pass
        else:
            raise AssertionError("unexpected SQL: " + sql)

    def fetchone(self):
        return self.result.pop(0) if self.result else None

    def fetchall(self):
        return self.result


@pytest.fixture
def db():
    return RolesDb()


@pytest.fixture
def mine():
    return {"grants": frozenset({ALL})}


@pytest.fixture
def client(monkeypatch, db, mine):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    for module in (roles, audit):
        monkeypatch.setattr(module, "get_db", lambda: db)
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, mine["grants"]))
    c = create_app().test_client()
    with c.session_transaction() as s:
        s["user"] = "alice"
    return c


POOL_GPU = {"object": "Pool", "action": "write", "scope": "gpu"}


def test_the_list_shows_each_role_with_its_grants(client):
    out = client.get("/api/roles", headers=HEADERS).get_json()["roles"]
    assert [(r["name"], r["builtin"]) for r in out] == [("admin", True), ("apps", False)]
    assert out[0]["grants"] == [{"object": "*", "action": "*", "scope": "*"}]


def test_a_role_is_created_with_checked_grants(client, db):
    r = client.post("/api/roles", headers=HEADERS, json={"name": "gpu-ops", "description": "the gpu pool",
                                                         "grants": [POOL_GPU, {"object": "Node", "action": "read"}]})
    assert r.status_code == 201
    assert db.grants["gpu-ops"] == {("Pool", "write", "gpu"), ("Node", "read", "*")}
    assert client.post("/api/roles", headers=HEADERS, json={"name": "gpu-ops", "grants": []}).status_code == 409


@pytest.mark.parametrize("body,message", [
    ({"name": "Bad Name", "grants": []}, "name must"),
    ({"name": "x", "grants": "all"}, "grants is a list"),
    ({"name": "x", "grants": [{"object": "Gadget", "action": "read"}]}, "unknown object"),
    ({"name": "x", "description": 5, "grants": []}, "description"),
])
def test_a_bad_role_is_refused(client, db, body, message):
    r = client.post("/api/roles", headers=HEADERS, json=body)
    assert r.status_code == 400 and message in r.get_json()["error"]
    assert "x" not in db.roles


def test_a_user_grants_and_takes_only_what_they_hold(client, db, mine):
    mine["grants"] = frozenset({("Role", "write", "*"), ("Role", "delete", "*"), ("Pool", "write", "gpu"),
                                ("App", "write", "*")})
    assert client.post("/api/roles", headers=HEADERS, json={"name": "gpu", "grants": [POOL_GPU]}).status_code == 201
    r = client.post("/api/roles", headers=HEADERS,
                    json={"name": "wide", "grants": [{"object": "Pool", "action": "write"}]})
    assert r.status_code == 403 and "Missing: write Pool *" in r.get_json()["error"]
    # Keeping a grant the user lacks is fine. Adding or removing one is not.
    db.grants["gpu"].add(("Image", "write", "*"))
    keep = [POOL_GPU, {"object": "Image", "action": "write"}, {"object": "App", "action": "write"}]
    assert client.put("/api/roles/gpu", headers=HEADERS, json={"grants": keep}).status_code == 200
    assert client.put("/api/roles/gpu", headers=HEADERS, json={"grants": [POOL_GPU]}).status_code == 403
    assert client.delete("/api/roles/gpu", headers=HEADERS).status_code == 403
    assert client.delete("/api/roles/apps", headers=HEADERS).status_code == 204


def test_the_built_in_admin_role_stays(client, db):
    assert client.put("/api/roles/admin", headers=HEADERS, json={"grants": []}).status_code == 400
    assert client.delete("/api/roles/admin", headers=HEADERS).status_code == 400
    assert db.grants["admin"] == {ALL}
    assert client.delete("/api/roles/nope", headers=HEADERS).status_code == 404


def test_every_user_reads_the_catalogue(client, mine):
    mine["grants"] = frozenset()
    objects = client.get("/api/permissions", headers=HEADERS).get_json()["objects"]
    assert {"object": "Audit", "actions": ["read"], "scope": None, "about": "the activity list"} in objects
    assert client.get("/api/roles", headers=HEADERS).status_code == 403
