"""Postgres connections. Keepalives close a connection whose server went away with the internal VIP,
so a LISTEN connection fails within a minute and its service connects again."""
import psycopg2

KEEPALIVES = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3}


def connect(dsn, timeout=5):
    return psycopg2.connect(dsn, connect_timeout=timeout, **KEEPALIVES)
