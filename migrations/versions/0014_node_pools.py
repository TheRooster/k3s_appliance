"""node pools: labels, rules, mount templates, pool of a worker (feature roadmap 3)

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("node_pools", sa.Column("os", sa.Text, nullable=False, server_default="alpine"))
    op.add_column("node_pools", sa.Column("labels", sa.dialects.postgresql.JSONB, nullable=False,
                                          server_default=sa.text("'{}'::jsonb")))
    op.add_column("node_pools", sa.Column("rules", sa.dialects.postgresql.JSONB, nullable=False,
                                          server_default=sa.text("'{}'::jsonb")))
    op.add_column("node_pools", sa.Column("mounts", sa.dialects.postgresql.JSONB, nullable=False,
                                          server_default=sa.text("'[]'::jsonb")))
    # Every worker so far belongs to the default pool.
    op.add_column("worker_nodes", sa.Column("pool", sa.Text, nullable=False, server_default="kube"))
    op.create_foreign_key("worker_nodes_pool", "worker_nodes", "node_pools", ["pool"], ["name"])
    # The pool labels last set on the node, so a later change can remove the ones that went away.
    op.add_column("worker_nodes", sa.Column("labels_applied", sa.dialects.postgresql.JSONB, nullable=False,
                                            server_default=sa.text("'{}'::jsonb")))
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops",
                               "kind IN ('remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker')")


def downgrade():
    op.execute("DELETE FROM node_ops WHERE kind = 'relabel_worker'")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN ('remove_worker', 'remove_admin', 'cleanup_join')")
    op.drop_column("worker_nodes", "labels_applied")
    op.drop_constraint("worker_nodes_pool", "worker_nodes")
    op.drop_column("worker_nodes", "pool")
    for col in ("mounts", "rules", "labels", "os"):
        op.drop_column("node_pools", col)
