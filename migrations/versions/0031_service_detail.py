"""a detail per admin service row, for the backup report (docs/backup-restore.md)

k8s-node-sync writes the last backup of its node as service 'backup': state ok, failed or none, and the status file
of the backup script as detail (time, directory, size, or the failed step and its error).

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("admin_services", sa.Column("detail", postgresql.JSONB, nullable=False,
                                              server_default=sa.text("'{}'::jsonb")))


def downgrade():
    op.drop_column("admin_services", "detail")
