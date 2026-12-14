"""drop lb_hosts: host names are served by an ingress, not by the load balancers (feature roadmap 5)

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("lb_hosts")


def downgrade():
    op.create_table(
        "lb_hosts",
        sa.Column("hostname", sa.Text, primary_key=True),
        sa.Column("namespace", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("app", sa.Text, nullable=False),
        sa.Column("address", sa.Text, nullable=False),
        sa.Column("tls", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(["namespace", "name"], ["lb_services.namespace", "lb_services.name"],
                                name="lb_hosts_service", ondelete="CASCADE"),
        sa.CheckConstraint("tls IN ('none', 'terminate', 'passthrough')", name="lb_hosts_tls"),
    )
