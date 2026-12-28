"""admin nodes report their hardware (worker images plan, step 8)

k8s-node-sync on each admin node writes hw_facts in the format of a worker's discovery post, and hw_checked_at on every
pass. The UI shows admin nodes and workers on the same card.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("admin_nodes", sa.Column("hw_facts", postgresql.JSONB, nullable=True))
    op.add_column("admin_nodes", sa.Column("hw_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("admin_nodes", "hw_checked_at")
    op.drop_column("admin_nodes", "hw_facts")
