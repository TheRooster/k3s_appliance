"""roles of grants, and namespaces as objects of the appliance (specs/permissions-plan.md)

A role holds grants (object, action, scope). A user holds roles. The users that exist at upgrade get role admin.
Namespaces move out of app manifests: each Namespace object of a manifest becomes a row of namespaces and leaves the
manifest's content and applied text, and each app gets one namespace. The cluster is not touched.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-30
"""
import re

import sqlalchemy as sa
import yaml
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

KINDS = ("'remove_worker', 'remove_admin', 'cleanup_join', 'relabel_worker', 'apply_manifest', 'delete_manifest', "
         "'deploy_app', 'delete_app', 'reboot_worker'")
NAMESPACE_CHECK = "name ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'"
VALID = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

# The seeded roles, as backend/app/permissions.py describes them on 2026-12-30. Only admin is fixed.
APP_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Service", "Ingress", "ConfigMap", "Secret",
             "PersistentVolumeClaim", "PersistentVolume", "ServiceAccount", "Role", "RoleBinding", "ClusterRole",
             "ClusterRoleBinding", "Other")
CLUSTER_KINDS = ("PersistentVolume", "ClusterRole", "ClusterRoleBinding", "Other")
READABLE = (("Node", "AdminNode", "Pool", "Image", "Namespace", "App") + tuple("App." + k for k in APP_KINDS)
            + ("SSHKey", "User", "Role", "Audit", "Status", "LoadBalancer"))
ROLES = {
    "admin": ("Everything, and the only role that grants itself", [("*", "*")]),
    "viewer": ("Reads every page, but not the text of Secret manifests",
               [(o, "read") for o in READABLE if o != "App.Secret"]),
    "apps": ("Namespaces and apps, with the kinds that stay inside a namespace",
             [(o, "read") for o in READABLE]
             + [(o, a) for o in ("App", "Namespace") + tuple("App." + k for k in APP_KINDS if k not in CLUSTER_KINDS)
                for a in ("write", "delete")]),
    "workers": ("Worker nodes, pools and worker images",
                [(o, "read") for o in READABLE if o != "App.Secret"]
                + [(o, a) for o in ("Node", "Pool", "Image") for a in ("write", "delete")]),
}


def _split(text):
    """(namespaces of the Namespace objects, namespaces named by the other objects, YAML without the Namespaces or
    None when nothing is left), or None when the text does not parse or holds no Namespace."""
    try:
        docs = [d for d in yaml.safe_load_all(text or "") if isinstance(d, dict)]
    except yaml.YAMLError:
        return None
    made = [d.get("metadata", {}).get("name") for d in docs if d.get("kind") == "Namespace"]
    used = [d.get("metadata", {}).get("namespace") for d in docs if d.get("kind") != "Namespace"]
    rest = [d for d in docs if d.get("kind") != "Namespace"]
    left = yaml.safe_dump_all(rest, sort_keys=False, default_flow_style=False) if rest else None
    return [n for n in made if isinstance(n, str)], [n for n in used if isinstance(n, str)], left, bool(made)


def _convert(conn):
    """Move the Namespace objects of the manifests into namespaces, and give each app one namespace."""
    rows = conn.execute(sa.text("SELECT app, name, content, applied FROM manifests ORDER BY app, position, name"))
    by_app = {}
    for app, name, content, applied in rows.fetchall():
        made, used, left, had = _split(content) or ([], [], content, False)
        found = by_app.setdefault(app, [[], []])
        found[0] += made
        found[1] += used
        if not had:
            continue
        applied_split = _split(applied)
        new_applied = applied_split[2] if applied_split else applied
        if left is None:
            conn.execute(sa.text("DELETE FROM manifests WHERE app = :a AND name = :n"), {"a": app, "n": name})
        else:
            conn.execute(sa.text("UPDATE manifests SET content = :c, applied = :p WHERE app = :a AND name = :n"),
                         {"c": left, "p": new_applied, "a": app, "n": name})
    for (app,) in conn.execute(sa.text("SELECT name FROM apps")).fetchall():
        made, used = by_app.get(app, [[], []])
        names = list(dict.fromkeys(made + used))
        good = [n for n in names if VALID.match(n) and not n.startswith("kube-")]
        chosen = good[0] if good else "default"
        conn.execute(sa.text("INSERT INTO namespaces (name, created_by) VALUES (:n, 'upgrade') "
                             "ON CONFLICT (name) DO NOTHING"), {"n": chosen})
        message = None
        if len(names) > 1 or (names and chosen != names[0]):
            message = ("The upgrade set namespace %s. Objects in %s stay in the cluster, but a save now puts every "
                       "object in %s." % (chosen, ", ".join(n for n in names if n != chosen) or chosen, chosen))
        conn.execute(sa.text("UPDATE apps SET namespace = :n, message = COALESCE(:m, message) WHERE name = :a"),
                     {"n": chosen, "m": message, "a": app})
    for made, _used in by_app.values():
        for n in made:
            if VALID.match(n) and not n.startswith("kube-"):
                conn.execute(sa.text("INSERT INTO namespaces (name, created_by) VALUES (:n, 'upgrade') "
                                     "ON CONFLICT (name) DO NOTHING"), {"n": n})


def upgrade():
    op.create_table(
        "roles",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("builtin", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("name ~ '^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$'", name="roles_name"),
    )
    op.create_table(
        "role_permissions",
        sa.Column("role", sa.Text, sa.ForeignKey("roles.name", ondelete="CASCADE"), nullable=False),
        sa.Column("object", sa.Text, nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        # * or the name of one object: a pool for Pool and Node, a namespace for Namespace, App and App.<Kind>.
        sa.Column("scope", sa.Text, nullable=False, server_default="*"),
        sa.PrimaryKeyConstraint("role", "object", "action", "scope"),
        sa.CheckConstraint("action IN ('read', 'write', 'delete', '*')", name="role_permissions_action"),
    )
    op.create_table(
        "user_roles",
        sa.Column("username", sa.Text, sa.ForeignKey("admin_users.username", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.Text, sa.ForeignKey("roles.name", ondelete="CASCADE"), nullable=False),
        sa.PrimaryKeyConstraint("username", "role"),
    )
    roles = sa.table("roles", sa.column("name"), sa.column("description"), sa.column("builtin"))
    grants = sa.table("role_permissions", sa.column("role"), sa.column("object"), sa.column("action"))
    op.bulk_insert(roles, [{"name": n, "description": d, "builtin": n == "admin"} for n, (d, _) in ROLES.items()])
    op.bulk_insert(grants, [{"role": n, "object": o, "action": a} for n, (_, g) in ROLES.items() for o, a in g])
    op.execute("INSERT INTO user_roles (username, role) SELECT username, 'admin' FROM admin_users")

    op.create_table(
        "namespaces",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("builtin", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(NAMESPACE_CHECK, name="namespaces_name"),
    )
    op.execute("INSERT INTO namespaces (name, builtin, created_by) VALUES ('default', true, 'install')")
    op.add_column("apps", sa.Column("namespace", sa.Text))
    _convert(op.get_bind())
    op.alter_column("apps", "namespace", nullable=False)
    op.create_foreign_key("apps_namespace", "apps", "namespaces", ["namespace"], ["name"])

    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN (%s, 'delete_namespace')" % KINDS)


def downgrade():
    op.execute("DELETE FROM node_ops WHERE kind = 'delete_namespace'")
    op.drop_constraint("node_ops_kind", "node_ops", type_="check")
    op.create_check_constraint("node_ops_kind", "node_ops", "kind IN (%s)" % KINDS)
    op.drop_constraint("apps_namespace", "apps", type_="foreignkey")
    op.drop_column("apps", "namespace")
    op.drop_table("namespaces")
    op.drop_table("user_roles")
    op.drop_table("role_permissions")
    op.drop_table("roles")
