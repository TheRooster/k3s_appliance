"""the admin UI certificate: self-signed, uploaded or from ACME (security review finding 5)

One row. source picks the certificate that nginx serves on every admin node. cert_pem and key_pem hold the uploaded
or the ACME certificate; self-signed uses the files that the installer made. The acme_* columns hold the ACME
settings, the DNS provider credentials (acme_dns_env, which the backend may write and not read) and the lego state
directory as a tar file (acme_state). The renewal service runs when renew_request is above renew_done.

Each seeded role that reads every page also gets read on Certificate.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tls_settings",
        sa.Column("id", sa.SmallInteger, primary_key=True, server_default="1"),
        sa.Column("source", sa.Text, nullable=False, server_default="self-signed"),
        sa.Column("cert_pem", sa.Text),
        sa.Column("key_pem", sa.Text),
        sa.Column("subject", sa.Text),
        sa.Column("issuer", sa.Text),
        sa.Column("not_after", sa.DateTime(timezone=True)),
        sa.Column("domains", postgresql.ARRAY(sa.Text)),
        sa.Column("acme_domains", postgresql.ARRAY(sa.Text)),
        sa.Column("acme_email", sa.Text),
        sa.Column("acme_server", sa.Text),
        sa.Column("acme_ca_pem", sa.Text),
        sa.Column("acme_dns_provider", sa.Text),
        sa.Column("acme_dns_env", postgresql.JSONB),
        sa.Column("acme_dns_env_names", postgresql.ARRAY(sa.Text)),
        sa.Column("acme_dns_resolvers", postgresql.ARRAY(sa.Text)),
        sa.Column("acme_propagation_wait", sa.Integer, nullable=False, server_default="0"),
        sa.Column("acme_state", sa.LargeBinary),
        sa.Column("renew_request", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("renew_done", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("acme_last_run", sa.DateTime(timezone=True)),
        sa.Column("acme_last_ok", sa.Boolean),
        sa.Column("acme_last_result", sa.Text),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_by", sa.Text),
        sa.CheckConstraint("id = 1", name="tls_settings_one_row"),
        sa.CheckConstraint("source IN ('self-signed', 'upload', 'acme')", name="tls_settings_source"),
    )
    op.execute("INSERT INTO tls_settings (id) VALUES (1)")
    op.execute("INSERT INTO role_permissions (role, object, action) "
               "SELECT name, 'Certificate', 'read' FROM roles WHERE name IN ('viewer', 'apps', 'workers') "
               "ON CONFLICT DO NOTHING")


def downgrade():
    op.execute("DELETE FROM role_permissions WHERE object = 'Certificate'")
    op.drop_table("tls_settings")
