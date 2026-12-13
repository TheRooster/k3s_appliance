"""manifests per node pool (feature roadmap 4)

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

OLD_KINDS = "kind IN ('remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker')"
NEW_KINDS = ("kind IN ('remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker', "
             "'check_manifest', 'delete_manifest')")


def upgrade():
    op.create_table(
        "manifests",
        sa.Column("name", sa.Text, primary_key=True),
        # The pool whose nodes run the pods of the manifest. NULL: the manifest applies to the whole cluster.
        sa.Column("pool", sa.Text, sa.ForeignKey("node_pools.name", name="manifests_pool")),
        # As the operator typed it.
        sa.Column("content", sa.Text, nullable=False),
        # The text that passed the server side dry run, with the pool nodeSelector added. The admin nodes
        # write this text to the k3s manifest directory. NULL until the first check passes.
        sa.Column("applied", sa.Text),
        sa.Column("state", sa.Text, nullable=False, server_default="checking"),
        sa.Column("message", sa.Text),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("state IN ('checking', 'valid', 'invalid', 'deleting')", name="manifests_state"),
        sa.CheckConstraint("name ~ '^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$'", name="manifests_name"),
    )
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", NEW_KINDS)


def downgrade():
    op.execute("DELETE FROM node_ops WHERE kind IN ('check_manifest', 'delete_manifest')")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", OLD_KINDS)
    op.drop_table("manifests")
