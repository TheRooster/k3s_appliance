"""public keys that may log in to workers that wait for pre-config (feature roadmap 7, specs/preconfig-ssh-plan.md)

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade():
    # The label names the key in the UI and in the API. public_key is "type base64-blob" with no comment, so the same
    # key cannot be stored twice under 2 labels.
    op.create_table(
        "worker_ssh_keys",
        sa.Column("label", sa.Text, primary_key=True),
        sa.Column("public_key", sa.Text, nullable=False, unique=True),
        sa.Column("fingerprint", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("label ~ '^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$'", name="worker_ssh_keys_label"),
    )


def downgrade():
    op.drop_table("worker_ssh_keys")
