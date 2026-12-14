"""load balancer tables and the guard for the role of the load balancer controller (feature roadmap 5)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

# The controller lb_ctl writes the key lb of the haproxy data and the key lb_tcp_ports of each iptables row, and
# nothing else of config_data. INSERT ... ON CONFLICT DO UPDATE fires this trigger for INSERT first, so an INSERT of
# lb_ctl is accepted when the row exists, and then it is checked like the UPDATE it becomes.
GUARD = """
CREATE OR REPLACE FUNCTION config_data_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  old_data jsonb;
  entry jsonb;
  port int;
BEGIN
  IF current_user = 'appliance_admin' AND (NEW.app_name <> 'nginx'
      OR (TG_OP = 'UPDATE' AND OLD.app_name <> 'nginx')) THEN
    RAISE EXCEPTION 'appliance_admin writes only the nginx data' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF current_user = 'lb_ctl' THEN
    IF NEW.app_name NOT IN ('haproxy', 'iptables') THEN
      RAISE EXCEPTION 'lb_ctl writes only the haproxy and iptables data' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'UPDATE' THEN
      IF NEW.app_name <> OLD.app_name OR NEW.scope <> OLD.scope THEN
        RAISE EXCEPTION 'lb_ctl does not move rows' USING ERRCODE = 'insufficient_privilege';
      END IF;
      old_data := OLD.data;
    ELSE
      SELECT data INTO old_data FROM config_data WHERE app_name = NEW.app_name AND scope = NEW.scope;
      IF NOT FOUND THEN
        RAISE EXCEPTION 'lb_ctl does not create rows' USING ERRCODE = 'insufficient_privilege';
      END IF;
    END IF;
    IF NEW.app_name = 'haproxy' THEN
      IF (NEW.data - 'lb') IS DISTINCT FROM (old_data - 'lb') THEN
        RAISE EXCEPTION 'lb_ctl changes only the key lb of the haproxy data' USING ERRCODE = 'insufficient_privilege';
      END IF;
    ELSE
      IF (NEW.data - 'lb_tcp_ports') IS DISTINCT FROM (old_data - 'lb_tcp_ports') THEN
        RAISE EXCEPTION 'lb_ctl changes only the key lb_tcp_ports of the iptables data'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
      IF NEW.data ? 'lb_tcp_ports' THEN
        IF jsonb_typeof(NEW.data -> 'lb_tcp_ports') <> 'array' THEN
          RAISE EXCEPTION 'lb_tcp_ports is a list' USING ERRCODE = 'check_violation';
        END IF;
        FOR entry IN SELECT * FROM jsonb_array_elements(NEW.data -> 'lb_tcp_ports') LOOP
          IF jsonb_typeof(entry) <> 'object' OR (entry - 'address' - 'port') <> '{}'::jsonb THEN
            RAISE EXCEPTION 'an entry of lb_tcp_ports is {address, port}' USING ERRCODE = 'check_violation';
          END IF;
          IF (entry ->> 'address') IS NULL OR (entry ->> 'port') IS NULL THEN
            RAISE EXCEPTION 'an entry of lb_tcp_ports has an address and a port' USING ERRCODE = 'check_violation';
          END IF;
          IF family((entry ->> 'address')::inet) <> 4 OR masklen((entry ->> 'address')::inet) <> 32 THEN
            RAISE EXCEPTION 'the address of an lb_tcp_ports entry is one IPv4 address' USING ERRCODE = 'check_violation';
          END IF;
          port := (entry ->> 'port')::int;
          IF NOT (port BETWEEN 1024 AND 29999 OR port IN (80, 443)) THEN
            RAISE EXCEPTION 'port % is outside 1024 to 29999, 80 and 443', port USING ERRCODE = 'check_violation';
          END IF;
          -- sshd, the API server and the kubelet bind every address. The admin UI and haproxy bind the external VIP
          -- alone. Ports 80 and 443 are open to a Service. The ports that bind an internal address clash with nothing here.
          IF port IN (6443, 6444, 10250)
              OR (port NOT IN (80, 443) AND COALESCE(NEW.data -> 'external_tcp_ports', '[]'::jsonb) @> to_jsonb(port))
              OR (entry ->> 'address' = NEW.data ->> 'external_vip'
                  AND COALESCE(NEW.data -> 'external_vip_tcp_ports', '[]'::jsonb) @> to_jsonb(port)) THEN
            RAISE EXCEPTION 'port % belongs to the appliance', port USING ERRCODE = 'check_violation';
          END IF;
        END LOOP;
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END $$
"""

OLD_GUARD = """
CREATE OR REPLACE FUNCTION config_data_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF current_user = 'appliance_admin' AND (NEW.app_name <> 'nginx'
      OR (TG_OP = 'UPDATE' AND OLD.app_name <> 'nginx')) THEN
    RAISE EXCEPTION 'appliance_admin writes only the nginx data' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$
"""


def upgrade():
    # One row per Service the controller looked at. state: active, refused or ignored (specs/ccm-research.md).
    op.create_table(
        "lb_services",
        sa.Column("namespace", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("app", sa.Text),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("message", sa.Text),
        sa.Column("address", sa.Text),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("namespace", "name", name="lb_services_pkey"),
        sa.CheckConstraint("state IN ('active', 'refused', 'ignored')", name="lb_services_state"),
    )
    # A port is unique per address of the pool.
    op.create_table(
        "lb_listeners",
        sa.Column("address", sa.Text, nullable=False),
        sa.Column("port", sa.Integer, nullable=False),
        sa.Column("namespace", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("node_port", sa.Integer, nullable=False),
        sa.Column("check_port", sa.Integer),
        sa.PrimaryKeyConstraint("address", "port", name="lb_listeners_pkey"),
        sa.ForeignKeyConstraint(["namespace", "name"], ["lb_services.namespace", "lb_services.name"],
                                name="lb_listeners_service", ondelete="CASCADE"),
        sa.CheckConstraint("port BETWEEN 1 AND 65535", name="lb_listeners_port"),
    )
    # A host name is unique across all addresses.
    op.create_table(
        "lb_hosts",
        sa.Column("hostname", sa.Text, primary_key=True),
        sa.Column("namespace", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("app", sa.Text, nullable=False),
        sa.Column("address", sa.Text, nullable=False),
        sa.Column("tls", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(["namespace", "name"], ["lb_services.namespace", "lb_services.name"],
                                name="lb_hosts_service", ondelete="CASCADE"),
        sa.CheckConstraint("tls IN ('none', 'terminate', 'passthrough')", name="lb_hosts_tls"),
    )
    op.execute(GUARD)


def downgrade():
    op.execute(OLD_GUARD)
    op.drop_table("lb_hosts")
    op.drop_table("lb_listeners")
    op.drop_table("lb_services")
