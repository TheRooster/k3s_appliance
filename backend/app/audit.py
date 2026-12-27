"""Rows of the audit_log table: who changed what. A row goes in through the cursor of the change, so a change that
rolls back leaves no row."""
from flask import session
from psycopg2.extras import Json


def record(cur, action, obj, detail=None):
    cur.execute("INSERT INTO audit_log (username, action, object, detail) VALUES (%s, %s, %s, %s)",
                (session["user"], action, obj, Json(detail or {})))
