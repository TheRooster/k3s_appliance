"""The audit hook writes a row for every successful change under /api/, and GET /api/audit lists the rows."""
from datetime import datetime, timezone

import pytest
from app import audit, auth, create_app

HEADERS = {"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin"}
AT = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


class AuditDb:
    """audit_log in memory. fail=True makes every statement raise."""
    def __init__(self):
        self.rows, self.sql, self.fail, self.result = [], [], False, []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        if self.fail:
            raise RuntimeError("database gone")
        self.sql.append((sql, list(args)))
        if sql.startswith("INSERT INTO audit_log"):
            self.rows.append((args[0], args[1], args[2], args[3].adapted))
        elif sql.startswith("SELECT audit_id"):
            limit = args[-1]
            self.result = [(n, AT, "admin", "create pool", "pools", {"status": 201}) for n in range(9, 9 - limit, -1)
                           if n > 0]

    def fetchall(self):
        return self.result


@pytest.fixture
def db():
    return AuditDb()


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(audit, "get_db", lambda: db)
    monkeypatch.setattr(auth, "get_db", lambda: db)
    monkeypatch.setattr(auth, "_session_now", lambda: (1.0, frozenset({("*", "*", "*")})))
    app = create_app()
    app.add_url_rule("/api/test/<thing>", "test_thing", lambda thing: ("", int(thing)),
                     methods=["GET", "POST", "PUT", "DELETE"])
    c = app.test_client()
    with c.session_transaction() as s:
        s["user"] = "alice"
    return c


def test_a_change_writes_a_row_with_the_route_and_the_safe_body_fields(client, db):
    r = client.post("/api/test/201", headers=HEADERS, json={"name": "web", "password": "hunter2", "force": True})
    assert r.status_code == 201
    assert db.rows == [("alice", "POST /api/test/<thing>", "test/201",
                        {"status": 201, "thing": "201", "name": "web", "force": True})]


def test_a_known_route_gets_its_label(client, db, monkeypatch):
    monkeypatch.setitem(audit.ACTIONS, "test_thing", "do the thing")
    client.delete("/api/test/204", headers=HEADERS)
    assert db.rows[0][1] == "do the thing"


@pytest.mark.parametrize("method,status", [("get", 200), ("post", 400), ("put", 409), ("delete", 500)])
def test_a_read_or_a_refused_change_writes_no_row(client, db, method, status):
    getattr(client, method)("/api/test/%d" % status, headers=HEADERS)
    assert db.rows == []


def test_routes_with_rows_of_their_own_are_left_out(client, db, monkeypatch):
    monkeypatch.setattr(audit, "OWN_ROWS", audit.OWN_ROWS | {"test_thing"})
    client.post("/api/test/201", headers=HEADERS)
    assert db.rows == []


def test_sign_out_keeps_the_name_of_the_user(client, db):
    assert client.post("/api/logout", headers=HEADERS).status_code == 200
    assert db.rows == [("alice", "sign out", "logout", {"status": 200})]


def test_a_long_field_is_cut(client, db):
    client.post("/api/test/201", headers=HEADERS, json={"nodes": ["n%d" % i for i in range(100)]})
    nodes = db.rows[0][3]["nodes"]
    assert isinstance(nodes, str) and len(nodes) == 200 and nodes.endswith("...")


def test_a_failed_row_leaves_the_response_alone(client, db):
    db.fail = True
    assert client.post("/api/test/201", headers=HEADERS).status_code == 201


def test_the_list_is_newest_first_with_a_next_page(client, db):
    r = client.get("/api/audit?limit=3&before=10&q=po_l%", headers=HEADERS)
    assert r.status_code == 200
    body = r.get_json()
    assert [e["id"] for e in body["entries"]] == [9, 8, 7] and body["more"] is True
    sql, args = db.sql[-1]
    assert "audit_id < %s" in sql and "ILIKE" in sql
    assert args == [10, "%po\\_l\\%%", "%po\\_l\\%%", "%po\\_l\\%%", 4]


@pytest.mark.parametrize("query", ["limit=x", "before=1.5"])
def test_the_list_refuses_a_bad_number(client, query):
    assert client.get("/api/audit?" + query, headers=HEADERS).status_code == 400


def test_the_list_needs_a_session(client):
    with client.session_transaction() as s:
        s.clear()
    assert client.get("/api/audit", headers=HEADERS).status_code == 401
