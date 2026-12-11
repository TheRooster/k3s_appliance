"""the backend role writes only the nginx data

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-10
"""
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    # config_data becomes the iptables, keepalived and haproxy files of root services. The backend
    # role needs it only for the bootstrap tokens (app nginx). A privilege cannot say that, a trigger can.
    op.execute("""
        CREATE FUNCTION config_data_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF current_user = 'appliance_admin' AND (NEW.app_name <> 'nginx'
              OR (TG_OP = 'UPDATE' AND OLD.app_name <> 'nginx')) THEN
            RAISE EXCEPTION 'appliance_admin writes only the nginx data' USING ERRCODE = 'insufficient_privilege';
          END IF;
          RETURN NEW;
        END $$""")
    op.execute("CREATE TRIGGER config_data_guard BEFORE INSERT OR UPDATE ON config_data "
               "FOR EACH ROW EXECUTE FUNCTION config_data_guard()")


def downgrade():
    op.execute("DROP TRIGGER config_data_guard ON config_data")
    op.execute("DROP FUNCTION config_data_guard()")
