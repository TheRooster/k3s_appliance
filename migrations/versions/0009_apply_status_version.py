"""app version in config_apply_status

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    # The version of the app a node runs. A template version no node runs cannot block a write.
    op.add_column("config_apply_status", sa.Column("app_version", sa.Text))


def downgrade():
    op.drop_column("config_apply_status", "app_version")
