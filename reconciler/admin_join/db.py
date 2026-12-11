"""The service's database connection and the admin_nodes query."""
import logging
import time

import psycopg2

from appliance_common.db import connect

log = logging.getLogger("admin-join")


class Conn:
    """The service's database connection. It goes through the internal VIP, which moves with the
    Patroni leader, also during a removal this service runs. Each `with conn` block first checks
    the connection and reconnects for up to RECONNECT_SECONDS, so a moving VIP does not end the
    operation. Use as `with conn, conn.cursor() as cur`."""

    RECONNECT_SECONDS = 60

    def __init__(self, dsn):
        self.dsn = dsn
        self.c = connect(dsn)

    def _ensure(self):
        end = time.monotonic() + self.RECONNECT_SECONDS
        while True:
            try:
                if self.c.closed:
                    self.c = connect(self.dsn)
                with self.c.cursor() as cur:
                    cur.execute("SELECT 1")
                self.c.rollback()
                return
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
                if time.monotonic() > end:
                    raise
                log.warning("database connection lost, reconnecting: %s", str(exc).strip())
                try:
                    self.c.close()
                except psycopg2.Error:
                    pass
                time.sleep(2)

    def __enter__(self):
        self._ensure()
        return self.c.__enter__()

    def __exit__(self, *exc):
        return self.c.__exit__(*exc)

    def cursor(self):
        return self.c.cursor()

    def rollback(self):
        if not self.c.closed:
            self.c.rollback()


def admin_nodes(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT node_id, host(internal_ip), internal_iface, vrrp_priority, ssh_host_key "
                    "FROM admin_nodes ORDER BY internal_ip")
        return cur.fetchall()
