"""the k3s node name each worker booted with (security review finding 3)

node-sync sets the protected pool label only on the k3s node of this name. k3s ties the name to the node password of
the row, so a node that joined with a stolen token under another name gets no pool. The backend writes the name when
it renders the boot script. Configured rows get the name their next boot will use, the rule of
backend/app/bootstrap.py build_context: the label when it is a hostname, else node- and 8 characters of the id.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("worker_nodes", sa.Column("k8s_name", sa.Text, nullable=True))
    op.execute("UPDATE worker_nodes SET k8s_name = CASE WHEN label ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$' "
               "THEN label ELSE 'node-' || left(node_id::text, 8) END WHERE pre_config IS NOT NULL")


def downgrade():
    op.drop_column("worker_nodes", "k8s_name")
