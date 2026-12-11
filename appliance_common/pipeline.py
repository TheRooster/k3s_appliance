"""Config-of-record write path (design doc 8.3). Shared by the admin backend and the seed CLI.

Every write renders the template of each known app_version against the data, stores the
sha256 of the output in config_rendered, and sends NOTIFY on the config_changed channel.
A stale version that no node runs and that fails to render loses its hash and blocks nothing.
"""
import hashlib
import json

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from . import CONFIG_CHANNEL


def render(template, data):
    """Render deterministically. Missing keys raise, so a bad template never gets a hash."""
    env = SandboxedEnvironment(undefined=StrictUndefined, keep_trailing_newline=True)
    return env.from_string(template).render(**(data or {}))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _notify(cur, app, scope):
    cur.execute("SELECT pg_notify(%s, %s)", (CONFIG_CHANNEL, json.dumps({"app": app, "scope": scope})))


def _refresh(cur, app, scope):
    """Upsert config_rendered for every app_version of app, using the data row for scope."""
    cur.execute("SELECT data FROM config_data WHERE app_name = %s AND scope = %s", (app, scope))
    row = cur.fetchone()
    if row is None:
        return
    # A version blocks the write when it fails to render only if it is the newest template or a
    # node reported running it. Any other version is stale: its hash row goes, and the write goes on.
    cur.execute(
        """SELECT t.app_version, t.template,
                  t.created_at = max(t.created_at) OVER ()
                  OR EXISTS (SELECT 1 FROM config_apply_status s
                             WHERE s.app_name = t.app_name AND s.app_version = t.app_version)
           FROM config_templates t WHERE t.app_name = %s""", (app,))
    for version, template, in_use in cur.fetchall():
        try:
            text = render(template, row[0])
        except Exception as exc:
            if in_use:
                raise ValueError("%s %s does not render for scope %s: %s" % (app, version, scope, exc))
            cur.execute("DELETE FROM config_rendered WHERE app_name = %s AND app_version = %s AND scope = %s",
                        (app, version, scope))
            continue
        cur.execute(
            """INSERT INTO config_rendered (app_name, app_version, scope, hash, rendered_at)
               VALUES (%s, %s, %s, %s, now())
               ON CONFLICT (app_name, app_version, scope)
               DO UPDATE SET hash = EXCLUDED.hash, rendered_at = EXCLUDED.rendered_at""",
            (app, version, scope, digest(text)))


def set_config_data(conn, app, scope, data):
    """Store data for (app, scope), refresh the hashes, notify. One transaction."""
    with conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO config_data (app_name, scope, data, updated_at)
               VALUES (%s, %s, %s::jsonb, now())
               ON CONFLICT (app_name, scope)
               DO UPDATE SET data = EXCLUDED.data, updated_at = now()""",
            (app, scope, json.dumps(data)))
        _refresh(cur, app, scope)
        _notify(cur, app, scope)


def set_template(conn, app, version, template):
    """Store the template for (app, version), refresh the hashes of every scope, notify."""
    with conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO config_templates (app_name, app_version, template, created_at)
               VALUES (%s, %s, %s, now())
               ON CONFLICT (app_name, app_version) DO UPDATE SET template = EXCLUDED.template""",
            (app, version, template))
        cur.execute("SELECT scope FROM config_data WHERE app_name = %s", (app,))
        for (scope,) in cur.fetchall():
            _refresh(cur, app, scope)
            _notify(cur, app, scope)


def set_template_and_data(conn, app, version, template, scope, data):
    """Replace the template of one version and the data of one scope in one transaction.
    Needed when both change shape together: each alone would not render against the other."""
    with conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO config_templates (app_name, app_version, template, created_at)
               VALUES (%s, %s, %s, now())
               ON CONFLICT (app_name, app_version) DO UPDATE SET template = EXCLUDED.template""",
            (app, version, template))
        cur.execute(
            """INSERT INTO config_data (app_name, scope, data, updated_at)
               VALUES (%s, %s, %s::jsonb, now())
               ON CONFLICT (app_name, scope)
               DO UPDATE SET data = EXCLUDED.data, updated_at = now()""",
            (app, scope, json.dumps(data)))
        cur.execute("SELECT scope FROM config_data WHERE app_name = %s", (app,))
        for (sc,) in cur.fetchall():
            if sc == scope:
                _refresh(cur, app, sc)
                _notify(cur, app, sc)


def update_config_data(conn, app, scope, change):
    """Read-modify-write one data row under a row lock. change(data) returns the new data, or
    None to leave the row alone. Hashes and NOTIFY follow in the same transaction."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT data FROM config_data WHERE app_name = %s AND scope = %s FOR UPDATE",
                    (app, scope))
        row = cur.fetchone()
        new = change(row[0] if row and row[0] else {})
        if new is None:
            return False
        cur.execute(
            """INSERT INTO config_data (app_name, scope, data, updated_at)
               VALUES (%s, %s, %s::jsonb, now())
               ON CONFLICT (app_name, scope)
               DO UPDATE SET data = EXCLUDED.data, updated_at = now()""",
            (app, scope, json.dumps(new)))
        _refresh(cur, app, scope)
        _notify(cur, app, scope)
        return True
