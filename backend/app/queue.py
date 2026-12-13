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
