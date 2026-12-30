"""The upgrade of migration 0032: Namespace objects leave the manifests, and each app gets one namespace."""
import importlib.util
import pathlib

import yaml

PATH = pathlib.Path(__file__).parents[2] / "migrations" / "versions" / "0032_permissions.py"
spec = importlib.util.spec_from_file_location("m0032", PATH)
m0032 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m0032)

NS = "apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n"
CM = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a, namespace: shop}\n"


def test_a_namespace_manifest_leaves_nothing():
    made, used, left, had = m0032._split(NS)
    assert (made, used, left, had) == (["shop"], [], None, True)


def test_a_mixed_manifest_keeps_its_other_objects():
    made, used, left, had = m0032._split(NS + "---\n" + CM)
    assert made == ["shop"] and used == ["shop"] and had
    assert [d["kind"] for d in yaml.safe_load_all(left)] == ["ConfigMap"]


def test_text_without_a_namespace_is_left_alone():
    made, used, left, had = m0032._split(CM)
    assert not had and used == ["shop"]
    assert m0032._split("a: [") is None


class Conn:
    """The statements of _convert against rows in memory."""
    def __init__(self, manifests, apps):
        self.manifests, self.apps, self.namespaces, self.messages = manifests, apps, set(), {}

    def execute(self, clause, params=None):
        sql, p = str(clause), params or {}
        rows = []
        if sql.startswith("SELECT app, name, content, applied"):
            rows = [(a, n, c, c) for a, n, c in self.manifests]
        elif sql.startswith("DELETE FROM manifests"):
            self.manifests = [m for m in self.manifests if (m[0], m[1]) != (p["a"], p["n"])]
        elif sql.startswith("UPDATE manifests"):
            self.manifests = [(a, n, p["c"] if (a, n) == (p["a"], p["n"]) else c) for a, n, c in self.manifests]
        elif sql.startswith("SELECT name FROM apps"):
            rows = [(a,) for a in self.apps]
        elif sql.startswith("INSERT INTO namespaces"):
            self.namespaces.add(p["n"])
        elif sql.startswith("UPDATE apps"):
            self.apps[p["a"]] = p["n"]
            self.messages[p["a"]] = p["m"]
        return Rows(rows)


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


def test_each_app_gets_the_namespace_of_its_objects_or_default():
    conn = Conn([("shop", "ns", NS), ("shop", "cfg", CM), ("odd", "cfg", CM.replace("shop", "kube-system")),
                 ("two", "a", CM), ("two", "b", CM.replace("shop", "lab"))],
                {"shop": None, "odd": None, "two": None, "empty": None})
    m0032._convert(conn)
    assert conn.apps == {"shop": "shop", "odd": "default", "two": "shop", "empty": "default"}
    assert [m[1] for m in conn.manifests if m[0] == "shop"] == ["cfg"]
    assert conn.namespaces == {"shop", "default"}
    assert conn.messages["shop"] is None and conn.messages["empty"] is None
    assert "Objects in lab" in conn.messages["two"] and "kube-system" in conn.messages["odd"]
