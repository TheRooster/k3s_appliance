"""worker readiness as reported by k3s

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    # NULL means k3s does not know the node. TRUE and FALSE follow its Ready condition.
    op.add_column("worker_nodes", sa.Column("k8s_ready", sa.Boolean, nullable=True))
    op.add_column("worker_nodes", sa.Column("k8s_ready_changed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("worker_nodes", "k8s_ready_changed_at")
    op.drop_column("worker_nodes", "k8s_ready")
