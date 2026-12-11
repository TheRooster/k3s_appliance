"""constraints on the worker tables

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-10
"""
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    # History rows of deleted nodes would fail the foreign key.
    op.execute("DELETE FROM worker_node_mac_history h WHERE NOT EXISTS "
               "(SELECT 1 FROM worker_nodes n WHERE n.node_id = h.node_id)")
    op.create_foreign_key("worker_node_mac_history_node", "worker_node_mac_history", "worker_nodes",
                          ["node_id"], ["node_id"])
    op.create_check_constraint("worker_nodes_status", "worker_nodes", "status IN ('pre_config', 'active', 'lost')")


def downgrade():
    op.drop_constraint("worker_nodes_status", "worker_nodes")
    op.drop_constraint("worker_node_mac_history_node", "worker_node_mac_history")
