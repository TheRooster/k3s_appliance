"""node_ops kind cleanup_join (deprovision plan D4)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    # cleanup_join: target is the join_id of a failed join whose node may be half joined.
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN ('remove_worker', 'remove_admin', 'cleanup_join')")


def downgrade():
    op.execute("DELETE FROM node_ops WHERE kind = 'cleanup_join'")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN ('remove_worker', 'remove_admin')")
