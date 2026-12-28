"""the image version each worker booted last (specs/worker-images-plan.md, step 8)

/ipxe/node writes worker_nodes.boot_image_id when it gives a configured node its boot. A node whose pool has another
version since then needs a reboot to run it.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("worker_nodes", sa.Column("boot_image_id", sa.Integer, nullable=True))
    op.create_foreign_key("worker_nodes_boot_image", "worker_nodes", "worker_images", ["boot_image_id"], ["image_id"],
                          ondelete="SET NULL")


def downgrade():
    op.drop_constraint("worker_nodes_boot_image", "worker_nodes", type_="foreignkey")
    op.drop_column("worker_nodes", "boot_image_id")
