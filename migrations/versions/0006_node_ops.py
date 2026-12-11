"""node operations queue (deprovision plan, task D0)

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    # One row per removal request. The join service on the controller runs them one at a time,
    # in one queue with the confirmed joins. state: requested -> running -> done or failed.
    op.create_table(
        "node_ops",
        sa.Column("op_id", sa.Integer, sa.Identity(), primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        # A worker node_id (uuid as text) or an admin node_id (hostname).
        sa.Column("target", sa.Text, nullable=False),
        # remove_admin only: the node is dead, so the steps on the node itself are skipped.
        sa.Column("force", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("controller", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False, server_default="requested"),
        sa.Column("progress", sa.Text),
        sa.Column("message", sa.Text),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("kind IN ('remove_worker', 'remove_admin')", name="node_ops_kind"),
        sa.CheckConstraint("state IN ('requested', 'running', 'done', 'failed')", name="node_ops_state"),
    )
    # At most one open operation per target.
    op.create_index("node_ops_one_open", "node_ops", ["target"], unique=True,
                    postgresql_where=sa.text("state IN ('requested', 'running')"))


def downgrade():
    op.drop_table("node_ops")
