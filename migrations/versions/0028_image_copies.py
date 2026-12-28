"""which admin node holds the files of which worker image version (specs/worker-images-plan.md, step 6)

image_copies: one row per version and admin node whose files are all there, with the right size and sha256.
image_hosts: the admin nodes whose image sync service ran recently. A pool gets a version only when every
one of them has a copy.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "image_copies",
        sa.Column("image_id", sa.Integer, sa.ForeignKey("worker_images.image_id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("node_id", sa.Text, sa.ForeignKey("admin_nodes.node_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("copied_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_table(
        "image_hosts",
        sa.Column("node_id", sa.Text, sa.ForeignKey("admin_nodes.node_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )


def downgrade():
    op.drop_table("image_hosts")
    op.drop_table("image_copies")
