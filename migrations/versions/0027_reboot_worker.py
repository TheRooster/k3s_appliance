"""reboot_worker operations: drain and reboot a joined worker (specs/generic-worker-ops-plan.md, R5)

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-27
"""
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

KINDS = ("'remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker', 'apply_manifest', 'delete_manifest', "
         "'deploy_app', 'delete_app'")


def upgrade():
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN (%s, 'reboot_worker')" % KINDS)


def downgrade():
    op.execute("DELETE FROM node_ops WHERE kind = 'reboot_worker'")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN (%s)" % KINDS)
