"""apps: several manifests that are deployed in order (feature roadmap 4, specs/manifests-plan.md)

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

KINDS = "'remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker', 'apply_manifest', 'delete_manifest'"
NAME_CHECK = "name ~ '^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$'"


def upgrade():
    op.create_table(
        "apps",
        sa.Column("name", sa.Text, primary_key=True),
        # The pool whose nodes run the pods of the app. NULL: the app applies to the whole cluster. Fixed at creation.
        sa.Column("pool", sa.Text, sa.ForeignKey("node_pools.name", name="apps_pool")),
        # idle: never deployed. deploying, deployed, failed: the last deploy. deleting: objects are being removed.
        sa.Column("state", sa.Text, nullable=False, server_default="idle"),
        sa.Column("message", sa.Text),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("state IN ('idle', 'deploying', 'deployed', 'failed', 'deleting')", name="apps_state"),
        sa.CheckConstraint(NAME_CHECK, name="apps_name"),
    )
    # Each manifest so far becomes an app of its own with the same name and pool.
    op.execute("INSERT INTO apps (name, pool, state, created_by, created_at) "
               "SELECT name, pool, CASE WHEN state = 'applied' THEN 'deployed' ELSE 'idle' END, created_by, created_at "
               "FROM manifests")
    op.add_column("manifests", sa.Column("app", sa.Text))
    op.add_column("manifests", sa.Column("position", sa.Integer, nullable=False, server_default="0"))
    op.execute("UPDATE manifests SET app = name")
    op.alter_column("manifests", "app", nullable=False)
    op.drop_constraint("manifests_pkey", "manifests", type_="primary")
    op.create_primary_key("manifests_pkey", "manifests", ["app", "name"])
    op.create_foreign_key("manifests_app", "manifests", "apps", ["app"], ["name"])
    op.drop_constraint("manifests_pool", "manifests", type_="foreignkey")
    op.drop_column("manifests", "pool")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN (%s, 'deploy_app', 'delete_app')" % KINDS)


def downgrade():
    op.execute("DELETE FROM node_ops WHERE kind IN ('deploy_app', 'delete_app')")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN (%s)" % KINDS)
    op.add_column("manifests", sa.Column("pool", sa.Text))
    op.execute("UPDATE manifests m SET pool = a.pool FROM apps a WHERE a.name = m.app")
    op.create_foreign_key("manifests_pool", "manifests", "node_pools", ["pool"], ["name"])
    op.drop_constraint("manifests_app", "manifests", type_="foreignkey")
    # Only one manifest of each app can stay, because the name was the key before.
    op.execute("DELETE FROM manifests m USING manifests o WHERE m.name = o.name AND m.app <> o.app AND m.app > o.app")
    op.drop_constraint("manifests_pkey", "manifests", type_="primary")
    op.create_primary_key("manifests_pkey", "manifests", ["name"])
    op.drop_column("manifests", "position")
    op.drop_column("manifests", "app")
    op.drop_table("apps")
