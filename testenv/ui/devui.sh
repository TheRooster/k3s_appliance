#!/usr/bin/env bash
# Run only the web UI on this machine, with demo data. No VM, no root, no cluster.
#   testenv/ui/devui.sh            start on http://localhost:8080/ui/ (user admin, or deployer with the apps role only;
#                                  password appliance)
#   testenv/ui/devui.sh --reset    the same, after the demo data is made anew
# UI_PORT and PG_PORT change the ports. Everything it installs or writes is in testenv/.state/ui.
# Postgres comes from PG_BIN, from the PATH, from Ubuntu or Debian packages unpacked into the state directory, or
# else from a postgres:16 container in Docker (macOS without Postgres). The container keeps no data between starts.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
STATE=$REPO/testenv/.state/ui
UI_PORT=${UI_PORT:-8080} PG_PORT=${PG_PORT:-54329}
export UV_PYTHON_INSTALL_DIR=$STATE/python UV_CACHE_DIR=$STATE/cache
mkdir -p "$STATE"
cd "$REPO"

case "${1:-}" in
  ""|--reset) ;;
  *) echo "usage: $0 [--reset]" >&2; exit 2 ;;
esac

if ! cmp -s requirements.txt "$STATE/installed.txt"; then
  echo "Installing Python packages into $STATE"
  [ -x "$STATE/uv/bin/uv" ] || python3 -m pip install -q --target "$STATE/uv" uv
  [ -x "$STATE/venv/bin/python" ] || "$STATE/uv/bin/uv" venv -q --python 3.12 "$STATE/venv"
  # pip and not uv: the package cache of uv fails on WSL 1.
  base=$("$STATE/venv/bin/python" -c 'import sys; print(sys.base_prefix)')
  # The backend imports yaml, which a node gets from its distribution and requirements.txt does not name.
  "$base/bin/python3" -m pip --python "$STATE/venv/bin/python" install -q -r requirements.txt pyyaml
  cp requirements.txt "$STATE/installed.txt"
fi

PG_BIN=${PG_BIN:-}
if [ -z "$PG_BIN" ] && command -v initdb >/dev/null; then PG_BIN=$(dirname "$(command -v initdb)"); fi
if [ -z "$PG_BIN" ] && ! command -v apt-get >/dev/null && command -v docker >/dev/null; then
  docker rm -f devui-pg >/dev/null 2>&1 || true
  docker run -d --rm --name devui-pg -p "127.0.0.1:$PG_PORT:5432" -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16 >/dev/null
  trap 'docker stop devui-pg >/dev/null' EXIT
  for _ in $(seq 60); do docker exec devui-pg pg_isready -q -h 127.0.0.1 -U postgres && break; sleep 1; done
  docker exec devui-pg pg_isready -q -h 127.0.0.1 -U postgres || { echo "Postgres in Docker did not start" >&2; exit 1; }
elif [ -z "$PG_BIN" ]; then
  if ! compgen -G "$STATE/pg/usr/lib/postgresql/*/bin/postgres" >/dev/null; then
    echo "Unpacking Postgres into $STATE"
    major=$(apt-cache depends postgresql | sed -n 's/.*Depends: postgresql-\([0-9]*\)$/\1/p' | head -1)
    mkdir -p "$STATE/debs"
    (cd "$STATE/debs" && apt-get download -q "postgresql-$major" "postgresql-client-$major" libpq5)
    for deb in "$STATE"/debs/*.deb; do dpkg -x "$deb" "$STATE/pg"; done
  fi
  PG_BIN=$(dirname "$(compgen -G "$STATE/pg/usr/lib/postgresql/*/bin/postgres" | head -1)")
  PG_LIB=$(dirname "$(find "$STATE/pg/usr/lib" -name 'libpq.so.5' | head -1)")
fi
pg() { LD_LIBRARY_PATH=${PG_LIB:-} "$PG_BIN/$1" "${@:2}"; }

if [ -n "$PG_BIN" ] && [ ! -f "$STATE/data/PG_VERSION" ]; then
  pg initdb -D "$STATE/data" -U postgres -A trust --no-sync -E UTF8 --locale=C >"$STATE/initdb.log"
fi
# The database holds demo data only, so fsync is off.
if [ -n "$PG_BIN" ]; then
  pg pg_ctl -D "$STATE/data" -s -w -t 30 -l "$STATE/postgres.log" \
    -o "-p $PG_PORT -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c fsync=off" start
  trap 'pg pg_ctl -D "$STATE/data" -s -m fast stop' EXIT
fi
trap 'exit 0' INT TERM

export ADMIN_DSN=postgresql://postgres@127.0.0.1:$PG_PORT/postgres DATABASE_URL=postgresql://postgres@127.0.0.1:$PG_PORT/postgres
export PYTHONPATH=$REPO:$REPO/backend PYTHONUNBUFFERED=1
"$STATE/venv/bin/python" testenv/ui/devui.py "$STATE" "$UI_PORT" "$@" &
server=$!
trap 'kill $server 2>/dev/null; wait $server 2>/dev/null; exit 0' INT TERM
wait $server
