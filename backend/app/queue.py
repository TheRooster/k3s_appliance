"""Queue a node operation for the join services (deprovision plan D0)."""
from appliance_common import JOIN_CHANNEL


def insert_op(cur, kind, target, created_by, force=False):
    """Add the operation and wake the join services. Returns the op id. A second open operation of the
    same kind and target raises psycopg2.errors.UniqueViolation."""
    cur.execute("INSERT INTO node_ops (kind, target, force, created_by) VALUES (%s, %s, %s, %s) RETURNING op_id",
                (kind, target, force, created_by))
    op_id = cur.fetchone()[0]
    cur.execute("SELECT pg_notify(%s, '')", (JOIN_CHANNEL,))
    return op_id
