"""Postgres access. One short-lived connection per request, opened through the DSN that points
at the shared internal address, so a Postgres restart or leader change needs no backend restart."""
import os
import time

import psycopg2
from flask import g

from appliance_common import db as common_db


def connect(attempts=3):
    """Open a connection. Retries briefly, then raises psycopg2.OperationalError."""
    for n in range(attempts):
        try:
            return common_db.connect(os.environ["ADMIN_DSN"], timeout=3)
        except psycopg2.OperationalError:
            if n == attempts - 1:
                raise
            time.sleep(1)


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()
