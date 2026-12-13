"""manifests are applied with kubectl, not written to the k3s manifest directory (feature roadmap 4)

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-13
"""
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

KINDS = "'remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker'"


def upgrade():
    op.drop_constraint("manifests_state", "manifests", type_="check")
    op.execute("UPDATE manifests SET state = 'applied' WHERE state = 'valid'")
    op.create_check_constraint("manifests_state", "manifests",
                               "state IN ('checking', 'applied', 'invalid', 'deleting')")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.execute("UPDATE node_ops SET kind = 'apply_manifest' WHERE kind = 'check_manifest'")
    op.create_check_constraint("node_ops_kind", "node_ops",
                               "kind IN (%s, 'apply_manifest', 'delete_manifest')" % KINDS)


def downgrade():
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.execute("UPDATE node_ops SET kind = 'check_manifest' WHERE kind = 'apply_manifest'")
    op.create_check_constraint("node_ops_kind", "node_ops",
                               "kind IN (%s, 'check_manifest', 'delete_manifest')" % KINDS)
    op.drop_constraint("manifests_state", "manifests", type_="check")
    op.execute("UPDATE manifests SET state = 'valid' WHERE state = 'applied'")
    op.create_check_constraint("manifests_state", "manifests",
                               "state IN ('checking', 'valid', 'invalid', 'deleting')")
