"""node pools and worker hostnames (feature roadmap 2)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

LABEL_FORMAT = "label ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'"


def upgrade():
    # A pool names its nodes <name>-<number>. next_number only grows, so a number is never reused.
    op.create_table(
        "node_pools",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("next_number", sa.Integer, nullable=False, server_default="1"),
        sa.CheckConstraint("name ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'", name="node_pools_name"),
        sa.CheckConstraint("next_number >= 1", name="node_pools_next_number"),
    )
    op.execute("INSERT INTO node_pools (name) VALUES ('kube')")
    # worker_nodes.label is the hostname. No code has set it so far, so every row is NULL.
    op.create_check_constraint("worker_nodes_label_format", "worker_nodes", "label IS NULL OR (%s)" % LABEL_FORMAT)
    op.create_index("worker_nodes_label_unique", "worker_nodes", ["label"], unique=True)
    # A removed worker's row is gone, so its operation keeps the name for the UI.
    op.add_column("node_ops", sa.Column("target_name", sa.Text))


def downgrade():
    op.drop_column("node_ops", "target_name")
    op.drop_index("worker_nodes_label_unique", "worker_nodes")
    op.drop_constraint("worker_nodes_label_format", "worker_nodes")
    op.drop_table("node_pools")
