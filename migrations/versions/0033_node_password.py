"""a random k3s node password per worker (security review finding 3)

A new row gets 64 random hex characters (2 UUIDs of pg_strong_random). A row made earlier stays NULL, and the
backend stores the HMAC password of the agent token that k3s already holds the hash of at the node's next boot.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("worker_nodes", sa.Column("node_password", sa.Text, nullable=True))
    op.execute("ALTER TABLE worker_nodes ALTER COLUMN node_password "
               "SET DEFAULT replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '')")


def downgrade():
    op.drop_column("worker_nodes", "node_password")
