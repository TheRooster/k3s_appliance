"""drop the OS field of pools and pre-configs (specs/generic-worker-ops-plan.md, R4)

The image of a node's pool decides its operating system, so node_pools.os and the "os" key of
worker_nodes.pre_config go.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_column("node_pools", "os")
    op.execute("UPDATE worker_nodes SET pre_config = pre_config - 'os' WHERE pre_config ? 'os'")


def downgrade():
    op.add_column("node_pools", sa.Column("os", sa.Text, nullable=False, server_default="alpine"))
    op.execute("""UPDATE worker_nodes SET pre_config = pre_config || '{"os": "alpine"}'::jsonb
                  WHERE pre_config IS NOT NULL AND jsonb_typeof(pre_config) = 'object'""")
