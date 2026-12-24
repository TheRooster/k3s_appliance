"""state of the services of each admin node, for the lights of the dashboard

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    # k8s-node-sync of each admin node writes its own rows on every pass. state is the word of systemctl is-active.
    # After valid_until the row says nothing about now: the node or its node sync has stopped.
    op.create_table(
        "admin_services",
        sa.Column("node_id", sa.Text, nullable=False),
        sa.Column("service", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("node_id", "service", name="admin_services_pkey"),
    )


def downgrade():
    op.drop_table("admin_services")
