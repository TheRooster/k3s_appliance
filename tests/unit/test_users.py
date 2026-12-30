"""The users API: list, add and delete users, and change the own password with the current one."""
from datetime import datetime, timezone

import pytest
from app import audit, auth, create_app, users
from werkzeug.security import generate_password_hash as werkzeug_hash

HEADERS = {"X-Appliance-Proxy": "s3cret", "Sec-Fetch-Site": "same-origin", "X-Forwarded-For": "192.0.2.7"}
AT = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


# conftest.py fakes scrypt on Apple's Python, so every scrypt hash matches every password there. pbkdf2 is real
# everywhere.
def generate_password_hash(password):
    return werkzeug_hash(password, method="pbkdf2:sha256:1000")


class UsersDb:
    """admin_users and login_failures in memory, for the statements of users.py."""
    def __init__(self):
        self.users = {"alice": generate_password_hash("old password"), "bob": generate_password_hash("bob password")}
        self.failures, self.valid_after, self.result, self.rowcount = [], {}, None, 0

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        self.result, self.rowcount = None, 0
        if sql.startswith("SELECT username, created_at"):
            self.result = [(u, AT) for u in sorted(self.users)]
        elif sql.startswith("INSERT INTO admin_users"):
            if args[0] not in self.users:
                self.users[args[0]] = args[1]
                self.result = [(args[0],)]
            else:
                self.result = []
        elif sql.startswith("DELETE FROM admin_users"):
            self.rowcount = 1 if self.users.pop(args[0], None) else 0
        elif sql.startswith("SELECT count(*) FROM login_failures"):
            self.result = [(sum(1 for f in self.failures if f == (args[0], args[1])),)]
        elif sql.startswith("SELECT password_hash"):
            self.result = [(self.users[args[0]],)] if args[0] in self.users else []
        elif sql.startswith("INSERT INTO login_failures"):
            self.failures.append(tuple(args))
        elif sql.startswith("UPDATE admin_users SET password_hash"):
            self.users[args[1]] = args[0]
            self.valid_after[args[1]] = 1000.0
            self.result = [(1000.0,)]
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
    return UsersDb()


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PROXY_SECRET", "s3cret")
    for name in ("INTERNAL_CIDR", "K3S_SERVER_URL", "K3S_AGENT_TOKEN"):
        monkeypatch.setenv(name, "x")
    for module in (users, auth, audit):
        monkeypatch.setattr(module, "get_db", lambda: db)
    monkeypatch.setattr(auth, "_session_now", lambda: 1.0)
    monkeypatch.setattr(users, "generate_password_hash", generate_password_hash)
    c = create_app().test_client()
    with c.session_transaction() as s:
        s["user"] = "alice"
    return c


def test_the_list_marks_the_signed_in_user(client):
    r = client.get("/api/users", headers=HEADERS)
    assert r.get_json() == {"users": [{"username": "alice", "created_at": AT.isoformat(), "me": True},
                                      {"username": "bob", "created_at": AT.isoformat(), "me": False}]}


def test_a_new_user_gets_a_hash_and_can_sign_in(client, db, monkeypatch):
    r = client.post("/api/users", headers=HEADERS, json={"username": "carol", "password": "carol password"})
    assert r.status_code == 201
    assert db.users["carol"] != "carol password"
    assert users.check_password_hash(db.users["carol"], "carol password")


@pytest.mark.parametrize("body,error", [
    ({"username": "carol"}, "password must hold"),
    ({"username": "carol", "password": "short"}, "password must hold"),
    ({"username": "carol", "password": "x" * 1025}, "password must hold"),
    ({"username": "-carol", "password": "long enough"}, "username must"),
    ({"username": "a" * 65, "password": "long enough"}, "username must"),
    ({"username": "car ol", "password": "long enough"}, "username must"),
])
def test_a_bad_user_is_refused(client, db, body, error):
    r = client.post("/api/users", headers=HEADERS, json=body)
    assert r.status_code == 400 and error in r.get_json()["error"]
    assert sorted(db.users) == ["alice", "bob"]


def test_an_existing_name_is_refused_and_keeps_its_password(client, db):
    before = db.users["bob"]
    r = client.post("/api/users", headers=HEADERS, json={"username": "bob", "password": "new bob password"})
    assert r.status_code == 409
    assert db.users["bob"] == before


def test_a_user_deletes_another_but_not_themselves(client, db):
    assert client.delete("/api/users/alice", headers=HEADERS).status_code == 400
    assert client.delete("/api/users/bob", headers=HEADERS).status_code == 204
    assert client.delete("/api/users/bob", headers=HEADERS).status_code == 404
    assert sorted(db.users) == ["alice"]


def test_a_password_change_needs_the_current_password_and_keeps_the_session(client, db):
    r = client.post("/api/password", headers=HEADERS, json={"current": "wrong", "new": "new password"})
    assert r.status_code == 403
    assert db.failures == [("alice", "192.0.2.7")]
    assert users.check_password_hash(db.users["alice"], "old password")
    r = client.post("/api/password", headers=HEADERS, json={"current": "old password", "new": "new password"})
    assert r.status_code == 200
    assert users.check_password_hash(db.users["alice"], "new password")
    with client.session_transaction() as s:
        assert s["login_at"] == s["seen_at"] == db.valid_after["alice"]


def test_a_short_new_password_is_refused(client, db):
    r = client.post("/api/password", headers=HEADERS, json={"current": "old password", "new": "short"})
    assert r.status_code == 400
    assert db.failures == []


def test_too_many_wrong_current_passwords_get_429(client, db):
    db.failures = [("alice", "192.0.2.7")] * auth.MAX_FAILURES
    r = client.post("/api/password", headers=HEADERS, json={"current": "old password", "new": "new password"})
    assert r.status_code == 429
    assert users.check_password_hash(db.users["alice"], "old password")


def test_the_audit_row_names_the_user_and_never_a_password(client, monkeypatch):
    rows = []
    monkeypatch.setattr(audit, "Json", lambda d: d)

    class Recorder(UsersDb):
        def execute(self, sql, args=()):
            if sql.startswith("INSERT INTO audit_log"):
                rows.append(args)
            else:
                super().execute(sql, args)

    rec = Recorder()
    for module in (users, auth, audit):
        monkeypatch.setattr(module, "get_db", lambda: rec)
    client.post("/api/users", headers=HEADERS, json={"username": "carol", "password": "carol password"})
    client.post("/api/password", headers=HEADERS, json={"current": "old password", "new": "new password"})
    assert [(r[1], r[2]) for r in rows] == [("add user", "users"), ("change password", "password")]
    assert rows[0][3] == {"status": 201, "username": "carol"}
    assert "password" not in str(rows[1][3]) and "old" not in str(rows[1][3])
