"""session revocation and failed login records

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    # A session that started before this time is refused. Logout and a password change set it.
    op.add_column("admin_users", sa.Column("sessions_valid_after", sa.TIMESTAMP(timezone=True)))
    # One row per failed login. The backend counts recent rows per username and deletes old ones.
    op.create_table(
        "login_failures",
        sa.Column("username", sa.Text, nullable=False),
        sa.Column("address", pg.INET),
        sa.Column("at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("login_failures_username_at", "login_failures", ["username", "at"])


def downgrade():
    op.drop_table("login_failures")
    op.drop_column("admin_users", "sessions_valid_after")
