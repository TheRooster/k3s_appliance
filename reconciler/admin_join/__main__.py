"""The service loop: python3 -m reconciler.admin_join"""
import logging
import os
import select
import subprocess
import time

import psycopg2

from appliance_common import JOIN_CHANNEL, node_id
from appliance_common.db import connect

from .db import Conn
from .errors import OpFailed
from .ops import run_join, run_op
from .queue import Lease, claim_next, fail_interrupted, set_op, set_row

log = logging.getLogger("admin-join")


def drain(conn, me):
    while True:
        item = claim_next(conn, me)
        if item is None:
            return
        kind, row = item
        item_id = row[0]
        if kind == "join":
            lease = Lease(conn.dsn, "admin_join_tokens", "join_id", item_id, me)
            lease.start()
            try:
                run_join(conn, me, row)
            except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
                set_row(conn, item_id, me, state="failed", progress="finished", message="join service error: %s" % exc)
                log.exception("join %d: service error", item_id)
            finally:
                lease.stop()
        else:
            lease = Lease(conn.dsn, "node_ops", "op_id", item_id, me)
            lease.start()
            try:
                run_op(conn, me, row)
            except OpFailed as exc:
                set_op(conn, item_id, me, state="failed", progress="finished", message=str(exc))
                log.warning("op %d: failed: %s", item_id, exc)
            except psycopg2.Error as exc:
                # An SQL error inside the op fails the op. A lost connection makes set_op raise too,
                # and the reconnect then marks the op interrupted.
                conn.rollback()
                set_op(conn, item_id, me, state="failed", progress="finished", message="database error: %s" % exc)
                log.warning("op %d: database error: %s", item_id, exc)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                set_op(conn, item_id, me, state="failed", progress="finished", message="join service error: %s" % exc)
                log.exception("op %d: service error", item_id)
            finally:
                lease.stop()
        # Wake the other nodes: the next item may be theirs.
        with conn, conn.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, '')", (JOIN_CHANNEL,))


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    poll = float(os.environ.get("ADMIN_JOIN_POLL", "30"))
    me = node_id()
    while True:
        try:
            conn = Conn(os.environ["ADMIN_JOIN_DSN"])
            listen = connect(os.environ["ADMIN_JOIN_DSN"])
            listen.autocommit = True
            with listen.cursor() as cur:
                cur.execute("LISTEN %s" % JOIN_CHANNEL)
            log.info("connected, controller %s", me)
            fail_interrupted(conn, me)
            while True:
                drain(conn, me)
                if select.select([listen], [], [], poll)[0]:
                    listen.poll()
                    listen.notifies.clear()
        except psycopg2.Error as exc:
            log.warning("database error, retry in 5 s: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
