"""Load balancer controller (feature roadmap 5, specs/workloads-lb-plan.md step L4).
One process: python3 -m reconciler.lb_controller

It publishes the Services of type LoadBalancer through haproxy. Every admin node runs it, and a Postgres session
advisory lock picks the one that works. The leader watches Services and Nodes. On each change, and at least every
LB_INTERVAL seconds (default 30), it lists both, computes the whole result with appliance_common.lb.plan, and writes it:

  1. the tables lb_services and lb_listeners,
  2. the key lb of the haproxy data and the key lb_tcp_ports of each iptables row (the config pipeline renders,
     validates and reloads from there),
  3. status.loadBalancer.ingress of each Service, and an Event when a Service is published or refused.

When the k3s API or the database cannot be reached it changes nothing, so an outage never removes a load balancer.
A Service that is gone from the cluster is gone from the next pass, and its address and ports are free again.

Needs LB_DSN, LB_TOKEN_FILE and LB_CA_FILE. Optional K3S_API (default https://127.0.0.1:6443), LB_INTERVAL.
"""

import datetime
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

import psycopg2

from appliance_common import lb
from appliance_common.db import connect
from appliance_common.pipeline import update_config_data

log = logging.getLogger("lb_controller")
LOCK_KEY = 0x4C4243  # "LBC"
LISTENER = re.compile(r"(\d+\.\d+\.\d+\.\d+:\d+)")
COMPONENT = "appliance-lb-controller"
DEBOUNCE = 0.5


class Gone(Exception):
    """The resource version of a watch expired (HTTP 410). The caller lists again."""


def read(path):
    with open(path) as f:
        return f.read().strip()


def watch_events(lines):
    """Yield (type, object) for each line of a watch stream. An ERROR event with code 410 raises Gone."""
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        event = json.loads(raw)
        if event["type"] == "ERROR":
            status = event.get("object") or {}
            if status.get("code") == 410:
                raise Gone(status.get("message", "resource version too old"))
            raise OSError("watch error: %s" % status.get("message", event))
        yield event["type"], event["object"]


class Kube:
    """The few calls of the k3s API that the controller needs. Plain urllib with a service account token."""

    def __init__(self, api, token_file, ca_file):
        self.api, self.token_file = api, token_file
        self.ctx = ssl.create_default_context(cafile=ca_file)

    def request(self, method, path, body=None, content_type="application/json", timeout=15):
        req = urllib.request.Request(
            self.api + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": "Bearer " + read(self.token_file),
                "Content-Type": content_type,
                "Accept": "application/json",
            },
        )
        return urllib.request.urlopen(req, timeout=timeout, context=self.ctx)

    def get(self, path):
        with self.request("GET", path) as resp:
            return json.load(resp)

    def services(self):
        return self.get("/api/v1/services")["items"]

    def nodes(self):
        return self.get("/api/v1/nodes")["items"]

    def watch(self, resource, resource_version):
        """Yield (type, object) until the server ends the watch (after about 4 minutes)."""
        path = "/api/v1/%s?watch=true&allowWatchBookmarks=true&timeoutSeconds=240&resourceVersion=%s" % (
            resource,
            resource_version,
        )
        try:
            resp = self.request("GET", path, timeout=270)
        except urllib.error.HTTPError as exc:
            if exc.code == 410:
                raise Gone(str(exc)) from exc
            raise
        with resp:
            yield from watch_events(resp)

    def patch_status(self, namespace, name, ingress):
        body = {"status": {"loadBalancer": {"ingress": ingress or None}}}
        path = "/api/v1/namespaces/%s/services/%s/status" % (namespace, name)
        self.request("PATCH", path, body, "application/merge-patch+json").close()

    def event(self, svc, kind, reason, message):
        meta = svc["metadata"]
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {
            "apiVersion": "v1",
            "kind": "Event",
            "metadata": {"generateName": meta["name"] + ".", "namespace": meta["namespace"]},
            "involvedObject": {
                "apiVersion": "v1",
                "kind": "Service",
                "namespace": meta["namespace"],
                "name": meta["name"],
                "uid": meta.get("uid"),
            },
            "reason": reason,
            "message": message,
            "type": kind,
            "source": {"component": COMPONENT},
            "firstTimestamp": now,
            "lastTimestamp": now,
            "count": 1,
        }
        self.request("POST", "/api/v1/namespaces/%s/events" % meta["namespace"], body).close()


def watcher(kube, resource, wake, stop):
    """Set wake on every change of a resource. A list gives the resource version, and a 410 lists again."""
    version = None
    while not stop.is_set():
        try:
            if version is None:
                version = kube.get("/api/v1/%s?limit=1" % resource)["metadata"]["resourceVersion"]
                wake.set()  # whatever changed while the watch was down
            for kind, obj in kube.watch(resource, version):
                version = obj["metadata"].get("resourceVersion", version)
                if kind != "BOOKMARK":
                    wake.set()
                if stop.is_set():
                    return
        except Gone:
            version = None
        except (OSError, ValueError, KeyError) as exc:
            log.warning("watch of %s failed, listing again: %s", resource, exc)
            version = None
            stop.wait(5)


class Store:
    """The database side of a pass. It runs as the role lb_ctl, which migration 0018 limits to these tables and keys."""

    def __init__(self, conn):
        self.conn = conn

    def read(self):
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SELECT name, pool FROM apps")
            apps = dict(cur.fetchall())
            cur.execute("SELECT scope, data FROM config_data WHERE app_name = 'iptables' ORDER BY scope")
            iptables = cur.fetchall()
            cur.execute("SELECT data FROM config_data WHERE app_name = 'haproxy' AND scope = 'global'")
            row = cur.fetchone()
            cur.execute("SELECT namespace, name, state, reason, message, address FROM lb_services")
            services = cur.fetchall()
            # The haproxy reconciler of a node reports a listener it could not bind (a port that another process holds).
            cur.execute(
                "SELECT node_id, error_message FROM config_apply_status "
                "WHERE app_name = 'haproxy' AND status = 'error' AND error_message LIKE %s",
                ("%haproxy does not listen on %",),
            )
            apply_errors = cur.fetchall()
        if not iptables or not row:
            raise RuntimeError("the haproxy and iptables data are not seeded yet")
        pool = (row[0] or {}).get("lb_pool") or ""
        vip = next((d["external_vip"] for _s, d in iptables if d.get("external_vip")), None)
        addresses = lb.pool_addresses(pool) if pool else ([vip] if vip else [])
        if not addresses:
            raise RuntimeError("no external address is known yet")
        missing = {}
        for node, message in apply_errors:
            for found in LISTENER.findall(message):
                missing.setdefault(found, []).append(node)
        return {
            "apps": apps,
            "missing": missing,
            "scopes": [s for s, _d in iptables],
            "reserved": lb.reserved_ports([d for _s, d in iptables]),
            "addresses": addresses,
            "previous": {"%s/%s" % (ns, n): (st, rs, msg) for ns, n, st, rs, msg, _a in services},
            "owners": {
                "addresses": {"%s/%s" % (ns, n): a for ns, n, st, _r, _m, a in services if st == "active" and a},
            },
        }

    def write(self, result, scopes):
        services = result["services"]
        with self.conn, self.conn.cursor() as cur:
            keys = [tuple(k.split("/", 1)) for k in services]
            if keys:
                cur.execute("DELETE FROM lb_services WHERE (namespace, name) NOT IN %s", (tuple(keys),))
            else:
                cur.execute("DELETE FROM lb_services")
            for key, svc in services.items():
                namespace, name = key.split("/", 1)
                cur.execute(
                    """INSERT INTO lb_services (namespace, name, app, state, reason, message, address)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (namespace, name) DO UPDATE SET app = EXCLUDED.app, state = EXCLUDED.state,
                         reason = EXCLUDED.reason, message = EXCLUDED.message, address = EXCLUDED.address,
                         updated_at = now()
                       WHERE (lb_services.app, lb_services.state, lb_services.reason, lb_services.message,
                              lb_services.address)
                             IS DISTINCT FROM (EXCLUDED.app, EXCLUDED.state, EXCLUDED.reason, EXCLUDED.message,
                                               EXCLUDED.address)""",
                    (
                        namespace,
                        name,
                        svc.get("app"),
                        svc["state"],
                        svc.get("reason"),
                        svc.get("message"),
                        svc.get("address"),
                    ),
                )
            cur.execute("DELETE FROM lb_listeners")
            for x in result["rows"]["listeners"]:
                cur.execute(
                    """INSERT INTO lb_listeners (address, port, namespace, name, node_port, check_port)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (x["address"], x["port"], x["namespace"], x["name"], x["node_port"], x["check_port"]),
                )
        # The pipeline renders from the data. A row that already holds the value is left alone, so no hash changes.
        new_lb = result["lb"]
        update_config_data(
            self.conn, "haproxy", "global", lambda d: None if d.get("lb") == new_lb else dict(d, lb=new_lb)
        )
        ports = result["tcp_ports"]
        for scope in scopes:
            update_config_data(
                self.conn,
                "iptables",
                scope,
                lambda d: None if d.get("lb_tcp_ports") == ports else dict(d, lb_tcp_ports=ports),
            )


def ingress_of(svc):
    items = ((svc.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
    # ipMode is left out: an API server that has the feature switched off drops it, and the pass would patch for ever.
    return [{"ip": i.get("ip"), "ports": i.get("ports") or []} for i in items]


def wanted_ingress(info):
    if info["state"] == "active":
        ingress = info["ingress"]
        return [{"ip": ingress["ip"], "ports": ingress["ports"]}], [ingress]
    return [], []


def reconcile(kube, store, last):
    """One pass. Returns the fingerprint of what was written, which the next pass compares with."""
    services, nodes = kube.services(), kube.nodes()
    data = store.read()
    result = lb.plan(
        services,
        nodes,
        data["apps"],
        data["addresses"],
        data["reserved"],
        owners=data["owners"],
    )
    # A listener that a node could not bind keeps its Service active. The Service carries the reason, so the
    # operator sees which node and port.
    for x in result["rows"]["listeners"]:
        nodes_without = data["missing"].get("%s:%d" % (x["address"], x["port"]))
        info = result["services"]["%s/%s" % (x["namespace"], x["name"])]
        if nodes_without and not info.get("reason"):
            info["reason"] = "ListenerMissing"
            info["message"] = "haproxy on %s does not listen on %s:%d. Another process may hold the port." % (
                ", ".join(sorted(nodes_without)),
                x["address"],
                x["port"],
            )
    fingerprint = json.dumps(
        {k: result[k] for k in ("services", "lb", "tcp_ports", "rows")}, sort_keys=True, default=str
    )
    by_key = {"%s/%s" % (s["metadata"]["namespace"], s["metadata"]["name"]): s for s in services}
    if fingerprint != last:
        store.write(result, data["scopes"])
        for key, info in sorted(result["services"].items()):
            now = (info["state"], info.get("reason"), info.get("message"))
            if data["previous"].get(key) == now:
                continue
            if info["state"] == "active" and not info.get("reason"):
                ports = ", ".join(str(p["port"]) for p in info["ingress"]["ports"])
                post(kube, by_key[key], "Normal", "Published", "published on %s, ports %s" % (info["address"], ports))
            else:
                post(kube, by_key[key], "Warning", info["reason"], info["message"])
            log.info("%s: %s %s", key, info["state"], info.get("reason") or "")
    for key, info in result["services"].items():
        if info["state"] == "ignored":
            continue
        want, _full = wanted_ingress(info)
        if ingress_of(by_key[key]) != want:
            meta = by_key[key]["metadata"]
            kube.patch_status(meta["namespace"], meta["name"], wanted_ingress(info)[1])
    return fingerprint


def post(kube, svc, kind, reason, message):
    try:
        kube.event(svc, kind, reason, message)
    except OSError as exc:
        log.warning("Event not created: %s", exc)


class Leader:
    """A session advisory lock on a connection of its own. It ends with the session, so a dead node frees it."""

    def __init__(self, dsn):
        self.dsn, self.conn = dsn, None

    def acquire(self):
        try:
            conn = connect(self.dsn)
            conn.autocommit = True
            with conn.cursor() as cur:
                # The name shows in pg_stat_activity, so an operator sees which node holds the lock.
                cur.execute(
                    "SELECT set_config('application_name', %s, false)", ("lb-controller@" + socket.gethostname(),)
                )
                cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
                held = cur.fetchone()[0]
        except psycopg2.Error as exc:
            log.warning("database not usable: %s", exc)
            return False
        if held:
            self.conn = conn
        else:
            conn.close()
        return held

    def alive(self):
        try:
            with self.conn.cursor() as cur:
                cur.execute("SELECT 1")
            return True
        except psycopg2.Error:
            return False

    def release(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def lead(kube, dsn, leader, interval):
    """Work as the leader until the lock is gone or the database fails."""
    store = Store(connect(dsn))
    wake, stop, last = threading.Event(), threading.Event(), None
    threads = [threading.Thread(target=watcher, args=(kube, r, wake, stop), daemon=True) for r in ("services", "nodes")]
    for t in threads:
        t.start()
    try:
        while leader.alive():
            wake.wait(interval)
            time.sleep(DEBOUNCE)
            wake.clear()
            try:
                last = reconcile(kube, store, last)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                log.warning("no change: %s", exc)
            except psycopg2.Error as exc:
                log.warning("database error, leadership starts again: %s", exc)
                return
    finally:
        stop.set()
        store.conn.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    kube = Kube(
        os.environ.get("K3S_API", "https://127.0.0.1:6443"), os.environ["LB_TOKEN_FILE"], os.environ["LB_CA_FILE"]
    )
    dsn, interval = os.environ["LB_DSN"], float(os.environ.get("LB_INTERVAL", "30"))
    leader = Leader(dsn)
    while True:
        if not leader.acquire():
            time.sleep(5)
            continue
        log.info("this node is the leader")
        try:
            lead(kube, dsn, leader, interval)
        finally:
            leader.release()
            log.info("leadership ended")
        time.sleep(2)


if __name__ == "__main__":
    main()
