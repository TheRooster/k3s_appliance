"""Bootstrap token allowlist (design doc 8.9). The tokens live in config_data for app 'nginx',
scope 'global', as {"tokens": {token: node_id}}. The nginx-reconciler turns that into the map
file that the internal nginx checks before a request reaches this backend.

A token expires TOKEN_TTL seconds after it was issued. Its issue time sits beside the map, in
"issued": {token: unix time}; the nginx template reads only "tokens". The backend refuses an
expired token, and every token change drops the expired ones from both."""
import time

from .config_store import update_config_data

APP, SCOPE = "nginx", "global"
TOKEN_TTL = 15 * 60


def _keep(data, keep):
    """data with only the tokens for which keep(token, node_id) is true and that have not expired.
    Returns None when nothing changes. A token with no issue time counts as expired."""
    now = time.time()
    tokens, issued = data.get("tokens", {}), data.get("issued", {})
    kept = {t: n for t, n in tokens.items() if keep(t, n) and now - issued.get(t, 0) < TOKEN_TTL}
    times = {t: issued[t] for t in kept}
    if kept == tokens and times == issued:
        return None
    return dict(data, tokens=kept, issued=times)


def issue(conn, node_id, token):
    """Allow token for node_id. A node holds one token, so earlier ones for it are dropped."""
    def change(data):
        data = _keep(data, lambda t, n: n != node_id) or data
        return dict(data, tokens=dict(data.get("tokens", {}), **{token: node_id}),
                    issued=dict(data.get("issued", {}), **{token: time.time()}))
    update_config_data(conn, APP, SCOPE, change)


def consume(conn, token):
    """Remove token. True for the one caller that removed it while it had not expired: the row lock
    of update_config_data orders parallel fetches."""
    found = []

    def change(data):
        live = _keep(data, lambda t, n: True) or data
        found.append(token in live.get("tokens", {}))
        return _keep(data, lambda t, n: t != token)

    update_config_data(conn, APP, SCOPE, change)
    return found == [True]


def revoke_for_node(conn, node_id):
    """Remove every token of node_id, for example when the node reaches 'active'."""
    return update_config_data(conn, APP, SCOPE, lambda data: _keep(data, lambda t, n: n != node_id))


def lookup(conn, token):
    """The node id of a token that has not expired, or None."""
    with conn.cursor() as cur:
        cur.execute("SELECT data -> 'tokens' ->> %s, (data -> 'issued' ->> %s)::float8 FROM config_data "
                    "WHERE app_name = %s AND scope = %s", (token, token, APP, SCOPE))
        row = cur.fetchone()
    conn.rollback()
    if row is None or row[0] is None or row[1] is None or time.time() - row[1] >= TOKEN_TTL:
        return None
    return row[0]
