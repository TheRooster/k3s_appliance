#!/usr/bin/env bash
# Applies Kea's native Postgres schema if missing, then the Alembic migrations.
# Needs DATABASE_URL (SQLAlchemy form). Finds kea-admin at runtime.
# Optional: KEA_DB_HOST, KEA_DB_NAME, KEA_DB_USER, KEA_DB_PASSWORD (kea-admin form).
set -euo pipefail
cd "$(dirname "$0")/.."
. installer/lib.sh
KEA_ADMIN="$(find_bin kea-admin)"

# alembic needs python3-psycopg2 to reach Postgres. Install both when missing.
command -v alembic >/dev/null 2>&1 \
  || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq alembic python3-psycopg2 >/dev/null

kea_args=(pgsql -h "${KEA_DB_HOST:-localhost}" -n "${KEA_DB_NAME:-kea}" -u "${KEA_DB_USER:-kea}" -p "${KEA_DB_PASSWORD:-}")

if ! "$KEA_ADMIN" db-version "${kea_args[@]}" >/dev/null 2>&1; then
  "$KEA_ADMIN" db-init "${kea_args[@]}"
fi
alembic upgrade head
