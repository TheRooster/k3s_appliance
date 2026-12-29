# shellcheck shell=bash
# Join path (design doc 4.3, join path plan J1b). Sourced by install.sh for --mode join.
# Uses from install.sh: die, say, STATE_DIR, CHECK_ONLY, INTERNAL_IFACE, the JOIN_* flags, lib.sh.
#
# The new node takes the address the admin UI reserved, authorizes the appliance SSH key from the
# admin block only, and posts its join request to the peer that issued the command. The operator
# confirms the request in the admin UI, then the peer runs the play on this node over SSH. This
# script prints the progress until the join ends. --check validates everything and checks the
# token with the peer, then removes what it added: nothing stays changed on either node.

join_main() {
  local k
  [ -z "$CONFIG_FILE" ] || die "--config is for the bootstrap mode. A join takes the command from the admin UI."
  for k in CIDR EXTERNAL_VIP ADMIN_USER ADMIN_PASSWORD PG_DATA_DIR HA_POSTURE LB_POOL; do
    [ -z "${!k}" ] || die "$k is a bootstrap input. A join takes its settings from the cluster."
  done
  [ "$DIFF" -eq 0 ] || die "--diff is for the bootstrap mode"
  [ -n "$JOIN_PEER" ] && [ -n "$JOIN_ADDRESS" ] && [ -n "$JOIN_PUBKEY" ] && [ -n "$JOIN_TOKEN" ] \
    || die "--mode join needs --peer, --address, --pubkey and --token. Copy the command from the admin UI."

  # A node with a cluster of its own, or one that joined already, never joins again.
  [ ! -f "$STATE_DIR/inputs" ] || die "this node already runs a cluster (bootstrap install). Only a node without an install can join."
  [ ! -f "$STATE_DIR/joined" ] || die "this node already joined a cluster ($(cat "$STATE_DIR/joined"))."

  [[ "$JOIN_TOKEN" =~ ^[A-Za-z0-9_-]{32,128}$ ]] || die "the token is malformed. Copy the command from the admin UI again."
  [[ "$JOIN_PUBKEY" =~ ^ssh-ed25519\ [A-Za-z0-9+/]+={0,2}(\ [A-Za-z0-9@._-]+)?$ ]] \
    || die "--pubkey must be one ssh-ed25519 public key line"

  # Prints: address, prefix, admin block as CIDRs (for the from= option).
  local net_out addr prefix block
  net_out="$(python3 - "$JOIN_ADDRESS" "$JOIN_PEER" <<'PY'
import ipaddress, sys
raw, peer_raw = sys.argv[1:3]
try:
    iface = ipaddress.ip_interface(raw)
    peer = ipaddress.ip_address(peer_raw)
except ValueError as exc:
    sys.exit("--address must be ADDRESS/PREFIX and --peer an address: %s" % exc)
net = iface.network
private = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
if iface.version != 4 or not any(net.subnet_of(p) for p in private) or net.prefixlen > 26:
    sys.exit("--address %s is not in an IPv4 private network of /26 or larger" % raw)
index = int(iface.ip) - int(net.network_address)
if not 3 <= index <= 32:
    sys.exit("--address %s is outside the join slots of the admin block (.3 to .32 of %s)" % (raw, net))
if peer not in net or not 2 <= int(peer) - int(net.network_address) <= 32 or peer == iface.ip:
    sys.exit("--peer %s is not another admin node address in %s" % (peer, net))
first, last = net.network_address + 2, net.network_address + 32
print(iface.ip, net.prefixlen, ",".join(str(n) for n in ipaddress.summarize_address_range(first, last)))
PY
)" || die "invalid join command"
  read -r addr prefix block <<<"$net_out"

  # Interfaces: external has the default route, internal holds the address or is the only other NIC.
  local ext
  ext="$(default_iface)"
  [ -n "$ext" ] || die "no default route found, so there is no external interface"
  [ -n "$INTERNAL_IFACE" ] || INTERNAL_IFACE="$(internal_iface_for "$addr" "$ext")" || exit 1
  [ -d "/sys/class/net/$INTERNAL_IFACE" ] || die "internal interface $INTERNAL_IFACE does not exist"
  [ "$INTERNAL_IFACE" != "$ext" ] || die "internal and external interface are both $INTERNAL_IFACE"

  # Identity the operator compares in the admin UI.
  local host host_key fp
  host="$(hostname -s)"
  [[ "$host" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "hostname '$host' must be one lowercase DNS label"
  [ -r /etc/ssh/ssh_host_ed25519_key.pub ] || die "no ed25519 SSH host key (/etc/ssh/ssh_host_ed25519_key.pub)"
  host_key="$(awk '{ print $1 " " $2 }' /etc/ssh/ssh_host_ed25519_key.pub)"
  fp="$(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | awk '{ print $2 }')"

  # The peer connects as root with the appliance key on port 22 of the internal address.
  local sshd conf
  sshd="$(find_bin sshd)" || die "sshd is not installed. The peer configures this node over SSH."
  conf="$("$sshd" -T -C "user=root,host=$JOIN_PEER,addr=$JOIN_PEER" 2>&1)" || die "sshd -T failed: $conf"
  case "$(awk '$1 == "permitrootlogin" { print $2 }' <<<"$conf")" in
    yes|prohibit-password|without-password) ;;
    *) die "sshd refuses root logins from $JOIN_PEER. Set PermitRootLogin prohibit-password for the admin block, then re-run." ;;
  esac
  [ "$(awk '$1 == "pubkeyauthentication" { print $2 }' <<<"$conf")" = yes ] || die "sshd has PubkeyAuthentication off"
  awk -v a="$addr" '$1 == "listenaddress" && ($2 == "0.0.0.0:22" || $2 == a ":22") { f = 1 } END { exit !f }' <<<"$conf" \
    || die "sshd does not listen on $addr port 22. Add ListenAddress $addr (or 0.0.0.0), then re-run."

  say "join as $host, internal $INTERNAL_IFACE $addr/$prefix, external $ext, peer $JOIN_PEER"
  say "SSH host key fingerprint: $fp (compare it with the admin UI before you confirm)"

  # The address goes up now, so the peer can reach this node. The play makes it persistent.
  local holder added=0
  holder="$(iface_of_ip "$addr")"
  if [ "$holder" != "$INTERNAL_IFACE" ]; then
    [ -z "$holder" ] || die "$addr is already on interface $holder"
    ip link set "$INTERNAL_IFACE" up
    ip addr add "$addr/$prefix" dev "$INTERNAL_IFACE"
    added=1
  fi
  if [ "$CHECK_ONLY" -eq 1 ] && [ "$added" -eq 1 ]; then
    # shellcheck disable=SC2064  # The trap removes the address added here, so it expands now.
    trap "ip addr del '$addr/$prefix' dev '$INTERNAL_IFACE' 2>/dev/null" EXIT
  fi

  if [ "$CHECK_ONLY" -eq 0 ]; then
    local home ak blob line
    home="$(getent passwd root | cut -d: -f6)"
    ak="$home/.ssh/authorized_keys"
    blob="$(awk '{ print $2 }' <<<"$JOIN_PUBKEY")"
    line="from=\"$block\" $JOIN_PUBKEY"
    install -d -m 0700 "$home/.ssh"
    if ! grep -qxF "$line" "$ak" 2>/dev/null; then
      # An earlier line with the same key (other options) is replaced.
      { [ -f "$ak" ] && grep -vF "$blob" "$ak" || true; echo "$line"; } > "$ak.new"
      chmod 0600 "$ak.new"
      mv "$ak.new" "$ak"
      say "appliance SSH key authorized for root from the admin block $block"
    fi
  fi

  JOIN_HOST="$host" JOIN_ADDR="$addr" JOIN_IFACE="$INTERNAL_IFACE" JOIN_HOST_KEY="$host_key" \
    JOIN_CHECK="$CHECK_ONLY" JOIN_PEER="$JOIN_PEER" JOIN_TOKEN="$JOIN_TOKEN" python3 - <<'PY' || exit 1
import json, os, sys, time, urllib.error, urllib.request

env = os.environ
base = "http://%s/admin-join" % env["JOIN_PEER"]


def say(msg):
    print("install.sh: " + msg, flush=True)


def call(path, body=None):
    """Return (HTTP status or None, JSON body)."""
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Join-Token": env["JOIN_TOKEN"]})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, {"error": str(e)}


def os_release():
    """Distribution id and major release, e.g. "debian 12". A cluster runs one of them."""
    info = {}
    with open("/etc/os-release") as f:
        for line in f:
            k, _, v = line.strip().partition("=")
            info[k] = v.strip('"')
    return "%s %s" % (info.get("ID", "unknown"), info.get("VERSION_ID", "").split(".")[0])


code, data = call("/request", {
    "token": env["JOIN_TOKEN"], "hostname": env["JOIN_HOST"], "address": env["JOIN_ADDR"],
    "internal_iface": env["JOIN_IFACE"], "ssh_host_key": env["JOIN_HOST_KEY"], "check": env["JOIN_CHECK"] == "1",
    "os": os_release()})
if code is None:
    sys.exit("install.sh: peer %s does not answer: %s" % (env["JOIN_PEER"], data["error"]))
if code not in (200, 202):
    sys.exit("install.sh: the peer refused the join request (HTTP %d): %s" % (code, data.get("error", "")))
if data.get("admin_nodes") == 1:
    say("warning: this join makes a 2-member etcd cluster. It stops when either member fails, so it "
        "tolerates no failure, the same as 1 member. Join a third admin node soon (design doc 6.2).")
if env["JOIN_CHECK"] == "1":
    say("check passed: the peer accepts the token (join state %s). Nothing was changed." % data["state"])
    sys.exit(0)

say("join request sent. Confirm it in the admin UI: Admin nodes, Join requests.")
last = None
while True:
    code, data = call("/status")
    if code == 200:
        state, progress = data["state"], data.get("progress")
        shown = (state, progress)
        if shown != last:
            say("%s%s" % (state, ": " + progress if progress else ""))
            last = shown
        if state == "done":
            say(data.get("message") or "joined")
            sys.exit(0)
        if state == "failed":
            sys.exit("install.sh: the join failed:\n%s" % (data.get("message") or ""))
        if state == "requested" and data.get("expired"):
            sys.exit("install.sh: the token expired before the request was confirmed. Issue a new join command.")
    elif code is not None and code != 503:
        sys.exit("install.sh: status refused (HTTP %d): %s" % (code, data.get("error", "")))
    # No answer or 503: the peer restarts services during the play. Keep asking.
    time.sleep(5)
PY

  [ "$CHECK_ONLY" -eq 1 ] && return 0
  mkdir -p "$STATE_DIR"
  chmod 0700 "$STATE_DIR"
  echo "peer $JOIN_PEER address $addr/$prefix at $(date -u +%FT%TZ)" > "$STATE_DIR/joined"
  say "join finished. This node is admin node $host at $addr."
}
