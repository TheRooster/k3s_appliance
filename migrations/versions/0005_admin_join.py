"""admin nodes and join tokens (join path plan, task J1)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-07
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import INET

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    # node_id is the hostname the node recorded in /etc/k8s-appliance/node-id.
    op.create_table(
        "admin_nodes",
        sa.Column("node_id", sa.Text, primary_key=True),
        sa.Column("hostname", sa.Text, nullable=False, unique=True),
        sa.Column("internal_ip", INET, nullable=False, unique=True),
        sa.Column("internal_iface", sa.Text, nullable=False),
        sa.Column("vrrp_priority", sa.Integer, nullable=False),
        sa.Column("ssh_host_key", sa.Text, nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    # One row per join command. The request fields stay NULL until the new node posts its request.
    # state: issued -> requested -> confirmed -> running -> done or failed. failed -> requested on a retry.
    op.create_table(
        "admin_join_tokens",
        sa.Column("join_id", sa.Integer, sa.Identity(), primary_key=True),
        sa.Column("token_hash", sa.Text, nullable=False, unique=True),
        sa.Column("address", INET, nullable=False),
        sa.Column("controller", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.Text, nullable=False, server_default="issued"),
        sa.Column("hostname", sa.Text),
        sa.Column("internal_iface", sa.Text),
        sa.Column("ssh_host_key", sa.Text),
        sa.Column("requested_at", sa.DateTime(timezone=True)),
        sa.Column("confirmed_by", sa.Text),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("progress", sa.Text),
        sa.Column("message", sa.Text),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("state IN ('issued', 'requested', 'confirmed', 'running', 'done', 'failed')",
                           name="admin_join_tokens_state"),
    )


def downgrade():
    op.drop_table("admin_join_tokens")
    op.drop_table("admin_nodes")
