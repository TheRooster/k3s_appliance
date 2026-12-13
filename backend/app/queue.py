"""Queue a node operation for the join services (deprovision plan D0)."""
from appliance_common import JOIN_CHANNEL


def insert_op(cur, kind, target, created_by, force=False, target_name=None):
    """Add the operation and wake the join services. Returns the op id. A second open operation of the
    same kind and target raises psycopg2.errors.UniqueViolation. target_name is what the UI shows for
    a target that is gone when the operation ends."""
    cur.execute("INSERT INTO node_ops (kind, target, force, created_by, target_name) VALUES (%s, %s, %s, %s, %s) "
                "RETURNING op_id", (kind, target, force, created_by, target_name))
    op_id = cur.fetchone()[0]
    cur.execute("SELECT pg_notify(%s, '')", (JOIN_CHANNEL,))
    return op_id


def insert_op_once(cur, kind, target, created_by, target_name=None):
    """As insert_op, but a target that has an open operation keeps it. Returns the op id, or None when one
    was open. A relabel that is running has read the labels already, so an edit that lands during the
    run needs one more save of the pool."""
    cur.execute("INSERT INTO node_ops (kind, target, created_by, target_name) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (target) WHERE state IN ('requested', 'running') DO NOTHING RETURNING op_id",
                (kind, target, created_by, target_name))
    row = cur.fetchone()
    if row is None:
        return None
    cur.execute("SELECT pg_notify(%s, '')", (JOIN_CHANNEL,))
    return row[0]
