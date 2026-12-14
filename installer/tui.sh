# shellcheck shell=bash disable=SC2034
# Whiptail screens for install.sh (feature roadmap 6). Sourced by install.sh.
# Uses from install.sh: die, say, HERE, STATE_DIR, default_iface, and the input variables MODE, CIDR,
# EXTERNAL_VIP, LB_POOL, ADMIN_USER, ADMIN_PASSWORD, HA_POSTURE, PG_DATA_DIR, INTERNAL_IFACE, JOIN_*.
#
# The screens fill the variables that the flags and the config file fill. They ask only for what is still
# empty, then show a review menu with every value. "Continue" runs the whole validation of install.sh as a
# check run (install.sh --check --non-interactive), so the screens hold no second copy of the rules. A refused
# value shows the message of the check and returns to the review menu. Nothing on the host changes
# before the operator picks Continue and the check passes.

TUI_TITLE="Kubernetes appliance installer"
TUI_ERROR=""

# tui_available: a terminal on input and output, and whiptail installed. Without one, install.sh keeps its prompts.
tui_available() {
  [ "$NON_INTERACTIVE" -eq 0 ] && [ -t 0 ] && [ -t 1 ] && command -v whiptail >/dev/null 2>&1
}

# tui_wanted: the screens run for a fresh node with a required input still empty. A node that has an install
# record resumes from it, and a run with every input supplied needs no terminal.
tui_wanted() {
  tui_available || return 1
  [ ! -f "$STATE_DIR/inputs" ] || return 1
  [ ! -f "$STATE_DIR/joined" ] || return 1
  case "${MODE:-bootstrap}" in
    join)
      [ -z "$JOIN_PEER" ] || [ -z "$JOIN_ADDRESS" ] || [ -z "$JOIN_PUBKEY" ] || [ -z "$JOIN_TOKEN" ]
      ;;
    bootstrap)
      # Join flags without --mode join get the refusal of install.sh.
      [ -z "$JOIN_PEER$JOIN_ADDRESS$JOIN_PUBKEY$JOIN_TOKEN" ] || return 1
      [ -z "$CIDR" ] || [ -z "$EXTERNAL_VIP" ] || [ -z "$ADMIN_USER" ] || [ -z "$ADMIN_PASSWORD" ] \
        || [ -z "$HA_POSTURE" ]
      ;;
    *) return 1 ;;
  esac
}

# whiptail writes the answer to stderr. The descriptor swap returns it on stdout.
tui() { whiptail --backtitle "$TUI_TITLE" "$@" 3>&1 1>&2 2>&3; }
tui_cancel() { die "cancelled. Nothing was changed."; }
tui_msg() { tui --title "$1" --msgbox "$2" "${3:-12}" 76 || true; }

# tui_input VAR TITLE TEXT: input box with the current value of VAR. Returns 1 on Cancel and keeps VAR.
tui_input() {
  local var="$1" reply
  reply="$(tui --title "$2" --inputbox "$3" 14 76 "${!var}")" || return 1
  printf -v "$var" '%s' "$reply"
}

# tui_menu VAR TITLE TEXT DEFAULT TAG ITEM...: menu that sets VAR to the chosen tag. Returns 1 on Cancel.
tui_menu() {
  local var="$1" title="$2" text="$3" default="$4" n reply opts=()
  shift 4
  n=$(( $# / 2 ))
  [ -z "$default" ] || opts=(--default-item "$default")
  reply="$(tui --title "$title" ${opts[@]+"${opts[@]}"} --menu "$text" $(( n + 9 > 24 ? 24 : n + 9 )) 76 "$n" "$@")" || return 1
  printf -v "$var" '%s' "$reply"
}

# --- Fields. Each returns 1 when the operator cancels it.
tui_f_cidr() {
  tui_input CIDR "Internal network" "CIDR of the internal network, private-use space (10/8, 172.16/12, 192.168/16), /26 or larger. For example 10.10.0.0/24. The installer takes .2 for this node, .1 for the internal VIP."
}

tui_f_iface() {
  local ext n name state mac addrs items=()
  ext="$(default_iface)"
  for n in /sys/class/net/*; do
    name="${n##*/}"
    { [ "$name" = lo ] || [ "$name" = "$ext" ] || [ ! -e "$n/device" ]; } && continue
    state="$(cat "$n/operstate" 2>/dev/null || true)"
    mac="$(cat "$n/address" 2>/dev/null || true)"
    addrs="$(ip -o -4 addr show dev "$name" 2>/dev/null | awk '{ printf "%s ", $4 }')"
    items+=("$name" "$mac ${state:-unknown} ${addrs:-no IPv4 address}")
  done
  if [ "${#items[@]}" -eq 0 ]; then
    tui_msg "Internal interface" "No second network interface found. The admin node needs two: external (${ext:-none}) and internal."
    die "no second network interface found. The admin node needs two: external (${ext:-none}) and internal."
  fi
  tui_menu INTERNAL_IFACE "Internal interface" "The external interface is ${ext:-unknown} (the default route). Choose the interface on the internal network." "$INTERNAL_IFACE" "${items[@]}"
}

tui_f_vip() {
  local ext addr
  ext="$(default_iface)"
  addr="$(ip -o -4 addr show dev "$ext" 2>/dev/null | awk '{ print $4; exit }')"
  tui_input EXTERNAL_VIP "External VIP" "Shared address for the admin UI and haproxy. It must be a free address in the external subnet (this node: ${addr:-no address on ${ext:-the external interface}}), not this node's own address."
}

tui_f_pool() {
  tui_input LB_POOL "Load balancer pool (optional)" "CIDR of addresses on the external subnet that you reserve for load balancers. Leave it empty for none. The range must hold no other host. It may not contain the external VIP, an address of this node or the gateway, 256 addresses at most."
}

tui_f_user() { tui_input ADMIN_USER "Admin user" "Name of the first admin UI user: 1 to 64 letters, digits, dot, dash or underscore."; }

tui_f_password() {
  local a b
  while :; do
    a="$(tui --title "Admin password" --passwordbox "Password of the first admin UI user, 8 characters or more." 10 76)" || return 1
    b="$(tui --title "Admin password" --passwordbox "Repeat the password." 10 76)" || return 1
    if [ "${#a}" -lt 8 ]; then
      tui_msg "Admin password" "The password needs 8 characters or more." 8
    elif [ "$a" != "$b" ]; then
      tui_msg "Admin password" "The two entries differ." 8
    else
      ADMIN_PASSWORD="$a"
      return 0
    fi
  done
}

tui_f_posture() {
  tui_menu HA_POSTURE "HA posture" "The posture is informational. It does not change what is installed." "$HA_POSTURE" \
    single "One admin node" ha3 "Three admin nodes (the other two join later)"
}

tui_f_pgdir() {
  tui_input PG_DATA_DIR "Postgres data directory (optional)" "Absolute path of the Postgres data directory. Leave it empty for the default under the Postgres home."
}

tui_f_peer() {
  tui_input JOIN_PEER "Peer admin node" "Internal address of the admin node that issued the join command. In the admin UI open Admin nodes, Add admin node: the command shows it as --peer."
}

tui_f_address() {
  tui_input JOIN_ADDRESS "Address of this node" "Internal address of this node as ADDRESS/PREFIX. The admin UI reserved it and shows it as --address."
}

tui_f_pubkey() {
  tui_input JOIN_PUBKEY "Appliance SSH key" "The public key line from the join command (--pubkey), starting with ssh-ed25519."
}

tui_f_token() {
  local reply
  reply="$(tui --title "Join token" --passwordbox "The join token from the admin UI (--token). It is used once and expires." 10 76)" || return 1
  JOIN_TOKEN="$reply"
}

# --- Checks: run install.sh as a check run with the collected values. TUI_ERROR holds its messages.
tui_check_bootstrap() {
  local work rc=0 k
  work="$(mktemp -d)"
  chmod 0700 "$work"
  ( umask 077
    for k in CIDR EXTERNAL_VIP LB_POOL ADMIN_USER ADMIN_PASSWORD HA_POSTURE PG_DATA_DIR INTERNAL_IFACE; do
      printf '%s=%s\n' "$k" "${!k}"
    done > "$work/config" )
  TUI_ERROR="$("$HERE/install.sh" --check --non-interactive --mode bootstrap --config "$work/config" 2>&1)" || rc=$?
  rm -rf "$work"
  return "$rc"
}

tui_check_join() {
  local rc=0
  TUI_ERROR="$(printf '%s\n' "$JOIN_TOKEN" | "$HERE/install.sh" --check --non-interactive --mode join \
    --peer "$JOIN_PEER" --address "$JOIN_ADDRESS" --pubkey "$JOIN_PUBKEY" --token - \
    --internal-iface "$INTERNAL_IFACE" 2>&1)" || rc=$?
  return "$rc"
}

# tui_refused: show the last lines of the check run that refused the values.
tui_refused() {
  tui_msg "These values are refused" "$(printf '%s\n' "$TUI_ERROR" | sed 's/^install.sh: //' | tail -n 12)" 20
}

# tui_row LABEL VALUE: one review line.
tui_row() { printf '%-26s %s' "$1" "$2"; }

tui_bootstrap() {
  local choice=install pw
  [ -n "$CIDR" ] || tui_f_cidr || tui_cancel
  [ -n "$INTERNAL_IFACE" ] || tui_f_iface || tui_cancel
  [ -n "$EXTERNAL_VIP" ] || tui_f_vip || tui_cancel
  [ -n "$ADMIN_USER" ] || tui_f_user || tui_cancel
  [ -n "$ADMIN_PASSWORD" ] || tui_f_password || tui_cancel
  [ -n "$HA_POSTURE" ] || tui_f_posture || tui_cancel
  while :; do
    pw="(not set)"
    [ -z "$ADMIN_PASSWORD" ] || pw="(set, hidden)"
    tui_menu choice "Review" "Choose a line to change it. Nothing changes on this host until you choose Continue and the check passes." "$choice" \
      cidr "$(tui_row "Internal network" "$CIDR")" \
      iface "$(tui_row "Internal interface" "$INTERNAL_IFACE")" \
      vip "$(tui_row "External VIP" "$EXTERNAL_VIP")" \
      pool "$(tui_row "Load balancer pool" "${LB_POOL:-none}")" \
      user "$(tui_row "Admin user" "$ADMIN_USER")" \
      password "$(tui_row "Admin password" "$pw")" \
      posture "$(tui_row "HA posture" "$HA_POSTURE")" \
      pgdir "$(tui_row "Postgres data directory" "${PG_DATA_DIR:-default}")" \
      install "Continue" quit "Quit without changes" || tui_cancel
    case "$choice" in
      cidr) tui_f_cidr || true ;;
      iface) tui_f_iface || true ;;
      vip) tui_f_vip || true ;;
      pool) tui_f_pool || true ;;
      user) tui_f_user || true ;;
      password) tui_f_password || true ;;
      posture) tui_f_posture || true ;;
      pgdir) tui_f_pgdir || true ;;
      quit) tui_cancel ;;
      install) if tui_check_bootstrap; then return 0; fi; tui_refused ;;
    esac
  done
}

tui_join() {
  local choice=install tok
  [ -n "$JOIN_PEER" ] || tui_f_peer || tui_cancel
  [ -n "$JOIN_ADDRESS" ] || tui_f_address || tui_cancel
  [ -n "$JOIN_PUBKEY" ] || tui_f_pubkey || tui_cancel
  [ -n "$JOIN_TOKEN" ] || tui_f_token || tui_cancel
  [ -n "$INTERNAL_IFACE" ] || tui_f_iface || tui_cancel
  while :; do
    tok="(not set)"
    [ -z "$JOIN_TOKEN" ] || tok="(set, hidden)"
    tui_menu choice "Review" "Choose a line to change it. The check contacts the peer with the token. Nothing stays changed on either node." "$choice" \
      peer "$(tui_row "Peer admin node" "$JOIN_PEER")" \
      address "$(tui_row "Address of this node" "$JOIN_ADDRESS")" \
      pubkey "$(tui_row "Appliance SSH key" "${JOIN_PUBKEY:0:40}")" \
      token "$(tui_row "Join token" "$tok")" \
      iface "$(tui_row "Internal interface" "$INTERNAL_IFACE")" \
      install "Continue" quit "Quit without changes" || tui_cancel
    case "$choice" in
      peer) tui_f_peer || true ;;
      address) tui_f_address || true ;;
      pubkey) tui_f_pubkey || true ;;
      token) tui_f_token || true ;;
      iface) tui_f_iface || true ;;
      quit) tui_cancel ;;
      install) if tui_check_join; then return 0; fi; tui_refused ;;
    esac
  done
}

# tui_main: choose the mode when it is empty, then collect the inputs of that mode.
tui_main() {
  if [ -z "$MODE" ]; then
    tui_menu MODE "Mode" "What should this node do?" bootstrap \
      bootstrap "Create a new cluster on this node" \
      join "Join a running cluster (needs the command from the admin UI)" || tui_cancel
  fi
  case "$MODE" in
    bootstrap) tui_bootstrap ;;
    join) tui_join ;;
  esac
  TUI_DONE=1
}
