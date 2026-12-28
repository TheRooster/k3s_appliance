"""type of each manifest, and the state of a manifest that was never applied

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-23
"""
import re

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

TYPES = ("Namespace", "PersistentVolume", "PersistentVolumeClaim", "ConfigMap", "Secret", "Service", "Ingress",
         "Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob")
KIND = re.compile(r"^kind:\s*[\"']?([A-Za-z]+)", re.M)


def upgrade():
    # The kind of the object that the manifest is about, for the list in the UI. The admin backend knows the values.
    op.add_column("manifests", sa.Column("type", sa.Text, nullable=False, server_default="Other"))
    conn = op.get_bind()
    for app, name, content in conn.execute(sa.text("SELECT app, name, content FROM manifests")).fetchall():
        kinds = set(KIND.findall(content))
        if len(kinds) == 1 and kinds <= set(TYPES):
            conn.execute(sa.text("UPDATE manifests SET type = :type WHERE app = :app AND name = :name"),
                         {"type": kinds.pop(), "app": app, "name": name})
    # saved: created together with its app, and no apply has reached it yet.
    op.drop_constraint("manifests_state", "manifests", type_="check")
    op.create_check_constraint("manifests_state", "manifests",
                               "state IN ('saved', 'checking', 'applied', 'invalid', 'deleting')")


def downgrade():
    op.drop_constraint("manifests_state", "manifests", type_="check")
    op.execute("UPDATE manifests SET state = 'invalid', message = 'not applied yet' WHERE state = 'saved'")
    op.create_check_constraint("manifests_state", "manifests",
                               "state IN ('checking', 'applied', 'invalid', 'deleting')")
    op.drop_column("manifests", "type")
