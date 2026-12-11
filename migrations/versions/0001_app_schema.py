"""app schema: config pipeline and worker node tables

Revision ID: 0001
Revises:
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # Design doc 8.4
    op.create_table(
        "config_templates",
        sa.Column("app_name", sa.Text, nullable=False),
        sa.Column("app_version", sa.Text, nullable=False),
        sa.Column("template", sa.Text),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True)),
        sa.PrimaryKeyConstraint("app_name", "app_version"),
    )
    op.create_table(
        "config_data",
        sa.Column("app_name", sa.Text, nullable=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("data", pg.JSONB),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("app_name", "scope"),
    )
    op.create_table(
        "config_rendered",
        sa.Column("app_name", sa.Text, nullable=False),
        sa.Column("app_version", sa.Text, nullable=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("hash", sa.Text),
        sa.Column("rendered_at", sa.TIMESTAMP(timezone=True)),
        sa.PrimaryKeyConstraint("app_name", "app_version", "scope"),
    )
    op.create_table(
        "config_apply_status",
        sa.Column("app_name", sa.Text, nullable=False),
        sa.Column("node_id", sa.Text, nullable=False),
        sa.Column("applied_hash", sa.Text),
        sa.Column("applied_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("status", sa.Text),
        sa.Column("error_message", sa.Text),
        sa.PrimaryKeyConstraint("app_name", "node_id"),
    )
    # Design doc 5.2
    op.create_table(
        "worker_nodes",
        sa.Column("node_id", pg.UUID, nullable=False),
        sa.Column("current_mac", pg.MACADDR),
        sa.Column("label", sa.Text),
        sa.Column("status", sa.Text),
        sa.Column("hw_facts", pg.JSONB),
        sa.Column("pre_config", pg.JSONB),
        sa.Column("last_seen_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True)),
        sa.PrimaryKeyConstraint("node_id"),
    )
    op.create_table(
        "worker_node_mac_history",
        sa.Column("node_id", pg.UUID, nullable=False),
        sa.Column("mac", pg.MACADDR, nullable=False),
        sa.Column("associated_at", sa.TIMESTAMP(timezone=True)),
        sa.PrimaryKeyConstraint("node_id", "mac"),
    )


def downgrade():
    for table in (
        "worker_node_mac_history",
        "worker_nodes",
        "config_apply_status",
        "config_rendered",
        "config_data",
        "config_templates",
    ):
        op.drop_table(table)
