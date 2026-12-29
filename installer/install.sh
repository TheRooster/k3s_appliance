#!/usr/bin/env bash
# Admin node installer: bootstrap a new cluster (design doc 4.1 and 4.2), or join a running one
# with the command from the admin UI (design doc 4.3, installer/join.sh).
#
# Every input comes from a flag, then the config file, then an interactive prompt (whiptail screens when whiptail
# is installed, installer/tui.sh). A run with all inputs supplied needs no terminal. The installer validates each input first, then applies
# installer/ansible/site.yml to this host. Its network role assigns the internal static address. Every role converges, so a
# re-run after a failure, or on a finished node, changes only what differs from the wanted state.
# A re-run with a different CIDR, interface or address is refused.
set -euo pipefail
# Services read the files this run creates. An operator umask such as 077 would hide them.
umask 022

HERE="$(cd "$(dirname "$0")" && pwd)"
STATE_DIR="${INSTALL_STATE_DIR:-/var/lib/k8s-appliance/install}"
LOG=/var/log/k8s-appliance-install.log

usage() {
  cat <<USAGE
Usage: $0 [--config FILE] [--cidr CIDR] [--external-vip IP] [--admin-user USER]
          [--admin-password PASS] [--pg-data-dir DIR] [--ha-posture single|ha3]
          [--lb-pool CIDR] [--mode bootstrap] [--internal-iface IFACE] [--non-interactive] [--check [--diff]]
       $0 --mode join --peer IP --address IP/PREFIX --pubkey KEY --token - [--internal-iface IFACE] [--check]

  --cidr             internal network, private-use space (10/8, 172.16/12, 192.168/16), /26 or larger
  --external-vip     shared external address for the admin UI and haproxy, on the external subnet
  --admin-user       first admin UI user
  --admin-password   first admin UI password, 8 characters or more (prefer the config file or a prompt,
                     a flag shows in the process list)
  --pg-data-dir      Postgres data directory (default: the Patroni default under the Postgres home)
  --ha-posture       single or ha3. Informational, it does not change what is installed
  --lb-pool          optional range on the external subnet that the operator reserves for load balancer addresses.
                     It may not hold the external VIP, an address of this node or the gateway. 256 addresses at most
  --mode             bootstrap (default) or join. A join takes its command from the admin UI:
                     "Admin nodes", "Add admin node". --peer, --address, --pubkey and --token come from it
  --token            "-" reads the join token from stdin, as the command from the admin UI does
  --internal-iface   interface for the internal network (detected when only one candidate exists)
  --non-interactive  fail on a missing input instead of asking. On a terminal with whiptail installed, a fresh node
                     with inputs missing gets whiptail screens (mode, interfaces, addresses, admin user, a review
                     menu). Without whiptail, plain prompts ask for the missing inputs
  --check            read and validate every input, print the plan, then stop (changes nothing)
  --diff             with --check, also run the Ansible play in check mode and show what it would change

The config file holds KEY=VALUE lines. Keys: CIDR EXTERNAL_VIP ADMIN_USER ADMIN_PASSWORD PG_DATA_DIR
HA_POSTURE MODE INTERNAL_IFACE. These pass through to the Ansible play when set: LB_POOL DNS_SERVERS K3S_CHANNEL K3S_VERSION
ALPINE_ARCHES ALPINE_FLAVOR ALPINE_KERNEL_ARGS ALPINE_MIRROR REBOOT_PORT RECONCILE_INTERVAL
NODE_SYNC_INTERVAL POWEROFF_IMAGE BACKUP_KEEP BACKUP_TIME.
USAGE
}

die() { echo "install.sh: $*" >&2; exit 1; }
say() { echo "install.sh: $*"; }

CONFIG_FILE="" CIDR="" EXTERNAL_VIP="" ADMIN_USER="" ADMIN_PASSWORD="" PG_DATA_DIR=""
HA_POSTURE="" MODE="" INTERNAL_IFACE="" NON_INTERACTIVE=0 CHECK_ONLY=0 DIFF=0
JOIN_PEER="" JOIN_ADDRESS="" JOIN_PUBKEY="" JOIN_TOKEN=""
PASSTHROUGH="LB_POOL DNS_SERVERS K3S_CHANNEL K3S_VERSION ALPINE_ARCHES ALPINE_FLAVOR ALPINE_KERNEL_ARGS ALPINE_MIRROR REBOOT_PORT RECONCILE_INTERVAL NODE_SYNC_INTERVAL POWEROFF_IMAGE BACKUP_KEEP BACKUP_TIME"
for k in $PASSTHROUGH; do eval "$k=\"\${$k:-}\""; done

# Flags are collected first and win over the config file.
declare -A FLAG
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG_FILE="${2:?--config needs a file}"; shift 2 ;;
    --cidr) FLAG[CIDR]="${2:?}"; shift 2 ;;
    --external-vip) FLAG[EXTERNAL_VIP]="${2:?}"; shift 2 ;;
    --admin-user) FLAG[ADMIN_USER]="${2:?}"; shift 2 ;;
    --admin-password) FLAG[ADMIN_PASSWORD]="${2:?}"; shift 2 ;;
    --pg-data-dir) FLAG[PG_DATA_DIR]="${2:?}"; shift 2 ;;
    --ha-posture) FLAG[HA_POSTURE]="${2:?}"; shift 2 ;;
    --mode) FLAG[MODE]="${2:?}"; shift 2 ;;
    --internal-iface) FLAG[INTERNAL_IFACE]="${2:?}"; shift 2 ;;
    --lb-pool) FLAG[LB_POOL]="${2:?}"; shift 2 ;;
    --peer) JOIN_PEER="${2:?}"; shift 2 ;;
    --address) JOIN_ADDRESS="${2:?}"; shift 2 ;;
    --pubkey) JOIN_PUBKEY="${2:?}"; shift 2 ;;
    --token) JOIN_TOKEN="${2:?}"; shift 2
      [ "$JOIN_TOKEN" != - ] || IFS= read -r JOIN_TOKEN || true ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    --diff) DIFF=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# --- Config file: KEY=VALUE lines only. The file is parsed, never executed.
if [ -n "$CONFIG_FILE" ]; then
  [ -r "$CONFIG_FILE" ] || die "cannot read config file $CONFIG_FILE"
  allowed=" CIDR EXTERNAL_VIP ADMIN_USER ADMIN_PASSWORD PG_DATA_DIR HA_POSTURE MODE INTERNAL_IFACE $PASSTHROUGH "
  while IFS= read -r line || [ -n "$line" ]; do
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" =~ ^[[:space:]]*([A-Z_]+)[[:space:]]*=[[:space:]]*(.*[^[:space:]])?[[:space:]]*$ ]] || continue
    key="${BASH_REMATCH[1]}" val="${BASH_REMATCH[2]:-}"
    case "$allowed" in *" $key "*) ;; *) die "config file: unknown key $key" ;; esac
    val="${val#\"}"; val="${val%\"}"; val="${val#\'}"; val="${val%\'}"
    printf -v "$key" '%s' "$val"
  done < "$CONFIG_FILE"
  if grep -q '^[[:space:]]*ADMIN_PASSWORD' "$CONFIG_FILE"; then
    perm="$(stat -c %a "$CONFIG_FILE" 2>/dev/null || stat -f %Lp "$CONFIG_FILE")"
    case "$perm" in *00) ;; *) die "config file $CONFIG_FILE holds a password and has mode $perm, run: chmod 600 $CONFIG_FILE" ;; esac
  fi
fi
for k in "${!FLAG[@]}"; do printf -v "$k" '%s' "${FLAG[$k]}"; done
[ "$DIFF" -eq 0 ] || [ "$CHECK_ONLY" -eq 1 ] || die "--diff needs --check"
[ "$DIFF" -eq 0 ] || [ -f "$STATE_DIR/inputs" ] \
  || die "--diff needs an installed node: the check run reads secrets and services that do not exist yet"

# --- Preflight
[ "$(id -u)" -eq 0 ] || die "run as root"
if command -v apt-get >/dev/null 2>&1; then PKG=apt
elif command -v dnf >/dev/null 2>&1; then PKG=dnf
else die "this release installs with apt-get (Debian, Ubuntu) or dnf (Rocky, RHEL and the like)"; fi
# pkg_refresh: refresh the package index. pkg_install PACKAGE...: install quietly. Each tries 5 times, 15 s apart,
# so a short DNS or mirror outage does not stop the install. The Ansible download tasks use the same numbers.
pkg_try() { local n; for n in 1 2 3 4 5; do "$@" && return 0; [ $n = 5 ] || { say "try $n of 5 failed, again in 15 s: $*" >&2; sleep 15; }; done; return 1; }
pkg_refresh() { if [ "$PKG" = apt ]; then pkg_try env DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null; else pkg_try dnf -q -y makecache >/dev/null; fi; }
pkg_install() { if [ "$PKG" = apt ]; then pkg_try env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y -qq "$@" >/dev/null; else pkg_try dnf -q -y install "$@" >/dev/null; fi; }
command -v python3 >/dev/null 2>&1 || die "python3 is required"
# The play writes found binary paths into units and accounts, and a join run on this node comes
# over SSH with systemd's PATH. The same PATH here keeps those paths equal (EL9 sudo puts /sbin
# first and leaves out /usr/local/bin, where etcd and k3s live).
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
. "$HERE/lib.sh"
. "$HERE/tui.sh"

# On a terminal with whiptail, a fresh node with inputs still missing gets screens in place of the prompts below.
TUI_DONE=""
if tui_wanted; then tui_main; fi

if [ "$MODE" = join ]; then
  . "$HERE/join.sh"
  join_main
  exit 0
fi
[ -z "$JOIN_PEER$JOIN_ADDRESS$JOIN_PUBKEY$JOIN_TOKEN" ] || die "--peer, --address, --pubkey and --token need --mode join"

# --- Earlier run: load its inputs, so a resume needs no flags and a conflicting input is refused.
mkdir -p "$STATE_DIR"
chmod 0700 "$STATE_DIR"
REC="$STATE_DIR/inputs"
declare -A OLD
if [ -f "$REC" ]; then
  while IFS='=' read -r k v; do [ -n "$k" ] && OLD[$k]="$v"; done < "$REC"
  for k in CIDR EXTERNAL_VIP INTERNAL_IFACE INTERNAL_IP; do
    cur="${!k:-}"
    if [ -n "$cur" ] && [ -n "${OLD[$k]:-}" ] && [ "$cur" != "${OLD[$k]}" ]; then
      die "an install already started on this node with $k=${OLD[$k]}. A different $k=$cur would corrupt it. Remove $STATE_DIR only after wiping the node."
    fi
    [ -n "$cur" ] || printf -v "$k" '%s' "${OLD[$k]:-}"
  done
  # The optional settings too: a re-run without --config keeps ALPINE_FLAVOR and the others.
  for k in ADMIN_USER PG_DATA_DIR HA_POSTURE MODE $PASSTHROUGH; do
    [ -n "${!k}" ] || printf -v "$k" '%s' "${OLD[$k]:-}"
  done
fi

# --- Prompts
interactive() { [ "$NON_INTERACTIVE" -eq 0 ] && [ -t 0 ]; }
# ask VAR "question" [secret]: set VAR from the terminal when it is empty.
ask() {
  local var="$1" prompt="$2" secret="${3:-}" reply
  [ -n "${!var}" ] && return 0
  interactive || { MISSING="$MISSING $var"; return 0; }
  if [ -n "$secret" ]; then
    read -r -s -p "$prompt: " reply; echo
    local again; read -r -s -p "Repeat: " again; echo
    [ "$reply" = "$again" ] || die "the two passwords differ"
  else
    read -r -p "$prompt: " reply
  fi
  printf -v "$var" '%s' "$reply"
}

MISSING=""
: "${MODE:=bootstrap}"
ask CIDR "Internal network CIDR, for example 10.10.0.0/24"
ask EXTERNAL_VIP "External VIP for the admin UI and haproxy, for example 192.0.2.10"
ask ADMIN_USER "Admin UI user name"
if [ ! -f "$STATE_DIR/admin-user-created" ]; then ask ADMIN_PASSWORD "Admin UI password (8 characters or more)" secret; fi
ask HA_POSTURE "HA posture (single or ha3)"
[ -z "$MISSING" ] || die "missing input(s):$MISSING. Pass them as flags or in --config FILE."
if [ -z "$PG_DATA_DIR" ] && [ -z "$TUI_DONE" ] && interactive; then
  read -r -p "Postgres data directory (empty for the default): " PG_DATA_DIR
fi

# --- Validation: every input is checked here, before any service is touched.
[ "$MODE" = bootstrap ] || die "mode must be bootstrap or join, got '$MODE'"
case "$HA_POSTURE" in
  single) ;;
  ha3) say "note: ha3 is informational. This install is a single node. The other two nodes join later." ;;
  *) die "ha-posture must be single or ha3, got '$HA_POSTURE'" ;;
esac
[[ "$ADMIN_USER" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || die "admin-user must be 1 to 64 letters, digits, dot, dash or underscore"
if [ ! -f "$STATE_DIR/admin-user-created" ]; then
  [ "${#ADMIN_PASSWORD}" -ge 8 ] || die "admin-password must be 8 characters or more"
fi
if [ -n "$PG_DATA_DIR" ]; then
  [[ "$PG_DATA_DIR" = /* ]] || die "pg-data-dir must be an absolute path, got '$PG_DATA_DIR'"
  [ ! -e "$PG_DATA_DIR" ] || [ -d "$PG_DATA_DIR" ] || die "pg-data-dir $PG_DATA_DIR exists and is not a directory"
fi

# Network checks and addresses (python3 for the arithmetic). Prints INTERNAL_IP on success.
INTERNAL_IP="$(python3 - "$CIDR" <<'PY'
import ipaddress, sys
raw = sys.argv[1]
try:
    net = ipaddress.ip_network(raw, strict=True)
except ValueError as exc:
    sys.exit("cidr '%s' is not a valid network address: %s" % (raw, exc))
if net.version != 4:
    sys.exit("cidr must be IPv4")
private = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
if not any(net.subnet_of(p) for p in private):
    sys.exit("cidr %s is not private-use space (RFC 1918: 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)" % raw)
if net.prefixlen > 26:
    sys.exit("cidr %s is too small: the layout needs .1 for the VIP, .2 to .32 for admin nodes and a pool from .33" % raw)
print(net.network_address + 2)
PY
)" || die "invalid cidr"
# A joined admin node holds another address of the admin block. Its recorded inputs name it.
[ -z "${OLD[INTERNAL_IP]:-}" ] || INTERNAL_IP="${OLD[INTERNAL_IP]}"

EXTERNAL_IFACE="$(default_iface)"
[ -n "$EXTERNAL_IFACE" ] || die "no default route found, so there is no external interface"
EXT_ADDR="$(ip -o -4 addr show dev "$EXTERNAL_IFACE" | awk '{ print $4; exit }')"
[ -n "$EXT_ADDR" ] || die "no IPv4 address on external interface $EXTERNAL_IFACE"
python3 - "$EXTERNAL_VIP" "$EXT_ADDR" "$CIDR" <<'PY' || die "invalid external-vip"
import ipaddress, sys
vip, ext, cidr = sys.argv[1:4]
try:
    ip = ipaddress.ip_address(vip)
except ValueError:
    sys.exit("external-vip '%s' is not an IP address" % vip)
if ip.version != 4:
    sys.exit("external-vip must be IPv4")
iface = ipaddress.ip_interface(ext)
if ip not in iface.network:
    sys.exit("external-vip %s is outside the external subnet %s" % (vip, iface.network))
if ip == iface.ip:
    sys.exit("external-vip %s is the host's own address on the external interface, it needs a separate address" % vip)
if ip in ipaddress.ip_network(cidr):
    sys.exit("external-vip %s is inside the internal network %s" % (vip, cidr))
PY

# The load balancer pool: a range of the external subnet that nothing else uses. The checks of the controller code
# run here, so a bad pool stops the install before any service changes.
if [ -n "$LB_POOL" ]; then
  GATEWAY="$(ip -o -4 route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "via") { print $(i + 1); exit } }')"
  python3 - "$LB_POOL" "$EXTERNAL_VIP" "$EXT_ADDR" "$CIDR" "$GATEWAY" "$HERE/.." <<'PY' || die "invalid lb-pool"
import ipaddress, sys
cidr, vip, ext, internal, gateway, root = sys.argv[1:7]
sys.path.insert(0, root)
from appliance_common import lb
net = ipaddress.ip_interface(ext).network
try:
    found = lb.validate_pool(
        cidr,
        {"the external VIP": vip, "the external address of this node": str(ipaddress.ip_interface(ext).ip),
         **({"the gateway": gateway} if gateway else {})},
        {"the internal network": internal},
    )
except ValueError as exc:
    sys.exit(str(exc))
if not ipaddress.ip_network(cidr).subnet_of(net):
    sys.exit("lb-pool %s is outside the external subnet %s" % (cidr, net))
print("lb-pool %s: %d addresses, %s to %s" % (cidr, len(found), found[0], found[-1]), file=sys.stderr)
PY
fi

if [ -z "$INTERNAL_IFACE" ]; then
  INTERNAL_IFACE="$(internal_iface_for "$INTERNAL_IP" "$EXTERNAL_IFACE")" || exit 1
fi
[ -d "/sys/class/net/$INTERNAL_IFACE" ] || die "internal interface $INTERNAL_IFACE does not exist"
[ "$INTERNAL_IFACE" != "$EXTERNAL_IFACE" ] || die "internal and external interface are both $INTERNAL_IFACE"

say "internal $INTERNAL_IFACE $INTERNAL_IP ($CIDR), external $EXTERNAL_IFACE VIP $EXTERNAL_VIP${LB_POOL:+ pool $LB_POOL}"
if [ "$CHECK_ONLY" -eq 1 ] && [ "$DIFF" -eq 0 ]; then
  say "check passed: mode=$MODE admin-user=$ADMIN_USER ha-posture=$HA_POSTURE pg-data-dir=${PG_DATA_DIR:-default}. Nothing was changed."
  exit 0
fi

# --- Ansible: install ansible-core when missing, then require the 2.14 floor (Debian 12).
REPO_DIR="$(dirname "$HERE")"
ANSIBLE_DIR="$HERE/ansible"
if ! command -v ansible-playbook >/dev/null 2>&1; then
  [ "$CHECK_ONLY" -eq 0 ] || die "--check --diff needs ansible-core, which is not installed yet"
  say "installing ansible-core"
  pkg_refresh
  pkg_install ansible-core || die "could not install ansible-core with $PKG"
fi
ANSIBLE_VERSION="$(ansible-playbook --version | sed -nE '1s/[^0-9]*([0-9]+\.[0-9]+(\.[0-9]+)?).*/\1/p')"
printf '%s\n' 2.14 "$ANSIBLE_VERSION" | sort -V -C || die "ansible-core $ANSIBLE_VERSION is older than 2.14"

# run_play [ansible-playbook options]: apply site.yml to this host. Inputs go in a 0700 directory.
# The admin password goes in its own 0600 file, removed when the play ends.
run_play() {
  local work rc=0 k
  work="$(mktemp -d)"
  # The optional config keys (DNS_SERVERS, K3S_VERSION, ALPINE_*, ...) reach the play through the environment.
  # shellcheck disable=SC2163  # k holds the name of the variable to export.
  for k in $PASSTHROUGH; do export "$k"; done
  chmod 0700 "$work"
  INPUT_PASSTHROUGH="$PASSTHROUGH" CIDR="$CIDR" INTERNAL_IP="$INTERNAL_IP" INTERNAL_IFACE="$INTERNAL_IFACE" \
    EXTERNAL_VIP="$EXTERNAL_VIP" ADMIN_USER="$ADMIN_USER" PG_DATA_DIR="$PG_DATA_DIR" HA_POSTURE="$HA_POSTURE" \
    MODE="$MODE" REPO_DIR="$REPO_DIR" ADMIN_PASSWORD="$ADMIN_PASSWORD" SAVE_INPUTS="${SAVE_INPUTS:-}" \
    python3 - "$work" <<'PY'
import json, os, sys
keys = "CIDR INTERNAL_IP INTERNAL_IFACE EXTERNAL_VIP ADMIN_USER PG_DATA_DIR HA_POSTURE MODE REPO_DIR".split()
out = {("internal_cidr" if k == "CIDR" else k.lower()): os.environ[k] for k in keys}
for k in os.environ["INPUT_PASSTHROUGH"].split():
    if os.environ.get(k):
        out[k.lower()] = os.environ[k]
os.umask(0o077)
with open(os.path.join(sys.argv[1], "inputs.json"), "w") as f:
    json.dump(out, f)
# The join service k8s-admin-join runs the play again with these inputs (join path plan J1).
if os.environ["SAVE_INPUTS"]:
    with open(os.environ["SAVE_INPUTS"], "w") as f:
        json.dump(out, f)
with open(os.path.join(sys.argv[1], "secret.json"), "w") as f:
    json.dump({"admin_password": os.environ["ADMIN_PASSWORD"]}, f)
PY
  echo "=== $(date -u +%FT%TZ) ansible-playbook site.yml $*" >> "$LOG"
  ANSIBLE_NOCOLOR=1 ANSIBLE_RETRY_FILES_ENABLED=0 ANSIBLE_LOCALHOST_WARNING=0 ANSIBLE_INVENTORY_UNPARSED_WARNING=0 \
    ansible-playbook -c local -i localhost, "$ANSIBLE_DIR/site.yml" \
      -e "ansible_python_interpreter=$(command -v python3)" -e "@$work/inputs.json" -e "@$work/secret.json" "$@" \
      >> "$LOG" 2>&1 || rc=$?
  rm -rf "$work"
  return "$rc"
}

touch "$LOG"; chmod 0600 "$LOG"
if [ "$CHECK_ONLY" -eq 1 ]; then
  start="$(wc -l < "$LOG")"
  rc=0; run_play --check --diff || rc=$?
  tail -n +"$((start + 1))" "$LOG"
  [ "$rc" -eq 0 ] || die "the check run failed"
  say "check run finished. Nothing was changed."
  exit 0
fi

# Record the inputs. The password is never written.
( umask 077
  { echo "CIDR=$CIDR"; echo "EXTERNAL_VIP=$EXTERNAL_VIP"; echo "INTERNAL_IFACE=$INTERNAL_IFACE"; echo "INTERNAL_IP=$INTERNAL_IP"
    echo "ADMIN_USER=$ADMIN_USER"; echo "PG_DATA_DIR=$PG_DATA_DIR"; echo "HA_POSTURE=$HA_POSTURE"
    echo "MODE=$MODE"
    for k in $PASSTHROUGH; do [ -z "${!k}" ] || echo "$k=${!k}"; done; } > "$REC" )

pkg_refresh

say "running the Ansible play"
start="$(wc -l < "$LOG")"
# The play runs from a copy at a fixed path. The join service and the other admin nodes use the
# same path, so every node reads the same templates and code (join path plan J2).
STAGED=/opt/k8s-appliance/repo
if [ "$REPO_DIR" != "$STAGED" ]; then
  rm -rf "$STAGED.new"
  install -d -m 0755 "$STAGED.new"
  ( cd "$REPO_DIR" && tar --exclude __pycache__ --exclude '._*' -cf - installer templates backend reconciler appliance_common migrations alembic.ini worker-images/hook ) \
    | tar -xf - -C "$STAGED.new"
  rm -rf "$STAGED.old"
  [ ! -d "$STAGED" ] || mv "$STAGED" "$STAGED.old"
  mv "$STAGED.new" "$STAGED"
  rm -rf "$STAGED.old"
  REPO_DIR="$STAGED" ANSIBLE_DIR="$STAGED/installer/ansible"
fi

if ! SAVE_INPUTS="$STATE_DIR/play-inputs.json" run_play; then
  echo "--- last lines of $LOG:" >&2
  tail -n 15 "$LOG" | sed 's/^/    /' >&2
  die "the Ansible play failed. Fix the cause and run the installer again."
fi
tail -n +"$((start + 1))" "$LOG" | sed -n '/^PLAY RECAP/,$p' | sed 's/^/    /'

say "install finished. Admin UI: https://$EXTERNAL_VIP:8443/ui/"
