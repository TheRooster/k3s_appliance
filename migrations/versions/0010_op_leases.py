"""shared operation queue with leases

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    # Any admin node may run a requested operation. controller is the node that took it, NULL before.
    op.alter_column("node_ops", "controller", nullable=True)
    # The running item's lease. The node that runs it renews it. Another node fails an item whose lease ran out.
    op.add_column("node_ops", sa.Column("lease_until", sa.TIMESTAMP(timezone=True)))
    op.add_column("admin_join_tokens", sa.Column("lease_until", sa.TIMESTAMP(timezone=True)))


def downgrade():
    op.drop_column("admin_join_tokens", "lease_until")
    op.drop_column("node_ops", "lease_until")
    op.execute("UPDATE node_ops SET controller = '' WHERE controller IS NULL")
    op.alter_column("node_ops", "controller", nullable=False)
