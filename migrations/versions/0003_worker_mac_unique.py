"""one worker row per MAC

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    # Concurrent discovery posts from one MAC must not create two nodes.
    op.create_index("worker_nodes_current_mac_key", "worker_nodes", ["current_mac"], unique=True)


def downgrade():
    op.drop_index("worker_nodes_current_mac_key", table_name="worker_nodes")
