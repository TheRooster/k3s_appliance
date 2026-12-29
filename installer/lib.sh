# shellcheck shell=bash
# Runtime detection helpers, sourced by install.sh and migrations/migrate.sh.
# Nothing here assumes a CPU architecture, a Postgres major version or a binary location.

# find_bin NAME: print the path of NAME from PATH or the usual sbin and Postgres directories.
find_bin() {
  local name="$1" dir
  command -v "$name" 2>/dev/null && return 0
  for dir in /usr/local/sbin /usr/sbin /sbin /usr/local/bin /usr/lib/postgresql/*/bin /usr/pgsql-*/bin; do
    [ -x "$dir/$name" ] && { echo "$dir/$name"; return 0; }
  done
  return 1
}

# default_iface: interface of the IPv4 default route, the external side of an admin node.
default_iface() {
  ip -o -4 route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }'
}

# iface_of_ip ADDRESS: name of the interface that holds the IPv4 ADDRESS.
iface_of_ip() {
  ip -o -4 addr show | awk -v ip="$1" '{ split($4, a, "/"); if (a[1] == ip) { print $2; exit } }'
}

# internal_iface_for ADDRESS EXTERNAL_IFACE: the interface that holds ADDRESS, else the only physical
# interface besides EXTERNAL_IFACE. Prints the name, or an error on stderr and returns 1.
internal_iface_for() {
  local found n name cands=()
  found="$(iface_of_ip "$1")"
  [ -n "$found" ] && { echo "$found"; return 0; }
  for n in /sys/class/net/*; do
    name="${n##*/}"
    [ "$name" = lo ] || [ "$name" = "$2" ] && continue
    [ -e "$n/device" ] || continue                     # skip virtual devices: bridges, tunnels, veth
    cands+=("$name")
  done
  case "${#cands[@]}" in
    1) echo "${cands[0]}" ;;
    0) echo "install.sh: no second network interface found. The admin node needs two: external ($2) and internal." >&2; return 1 ;;
    *) echo "install.sh: several interfaces could be the internal one (${cands[*]}). Choose with --internal-iface." >&2; return 1 ;;
  esac
}
