"""operator-supplied worker images and the pool assignment (specs/worker-images-plan.md, step 3)

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    # arches maps each architecture (x86_64, aarch64) to the file names under images/<name>/<version>/<arch>/:
    # {"aarch64": {"kernel": "vmlinuz", "initrd": "initrd", "root": "root.squashfs"}}
    # kernel_args may not hold a control character, so no newline can add a command to the iPXE script.
    op.create_table(
        "worker_images",
        sa.Column("image_id", sa.Integer, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("arches", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("kernel_args", sa.Text, nullable=False, server_default=""),
        sa.Column("state", sa.Text, nullable=False, server_default="uploading"),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("name", "version", name="worker_images_name_version"),
        sa.CheckConstraint("name ~ '^[a-z0-9][a-z0-9-]{0,62}$'", name="worker_images_name"),
        sa.CheckConstraint("version >= 1", name="worker_images_version"),
        sa.CheckConstraint("state IN ('uploading', 'ready')", name="worker_images_state"),
        sa.CheckConstraint("kernel_args !~ '[[:cntrl:]]'", name="worker_images_kernel_args"),
    )
    # NULL means the built-in Alpine boot.
    op.add_column("node_pools", sa.Column("image_id", sa.Integer, nullable=True))
    op.create_foreign_key("node_pools_image", "node_pools", "worker_images", ["image_id"], ["image_id"],
                          ondelete="RESTRICT")


def downgrade():
    op.drop_constraint("node_pools_image", "node_pools", type_="foreignkey")
    op.drop_column("node_pools", "image_id")
    op.drop_table("worker_images")
