# Homelab Cluster Appliance — Design Document

Status: draft v0.1
Scope: bootstraps a two-NIC "admin node" that provides DHCP/PXE provisioning
on its internal interface and an admin UI + ingress on its external interface,
and shepherds bare-metal nodes through PXE boot into a k3s cluster whose
control plane (etcd) is co-located with the admin node(s) for HA.

---

## 1. Goals / non-goals

**Goals**
- Built from individually-chosen open-source components, not an existing
  all-in-one platform.
- Repeatable, scripted install of the admin node from bare metal.
- Admin node(s) participate in the k3s control plane and etcd quorum, so
  cluster state survives all worker nodes being down.
- Admin node itself supports HA (multiple admin nodes, floating VIP).
- Worker node OS is pluggable — v1 targets a single diskless image, but the
  provisioning flow must not hard-code assumptions that block adding more
  node OS options later.

**Non-goals (v1)**
- Not a general-purpose bare-metal provisioning product — scoped to one
  internal L2 segment, one admin uplink.
- No BGP-based routing/failover — L2 (keepalived VRRP) only.

---

## 2. Components

| Function | Component |
|---|---|
| DHCP | Kea (multiple active instances, shared Postgres lease/host backend — §6.1) |
| DHCP lease/config backend | PostgreSQL |
| Distributed config store | etcd (externalized — shared by Patroni and k3s, §2.1) |
| PXE chainload / boot file transfer | tftpd-hpa (serves iPXE binary) |
| iPXE script / image hosting | nginx (internal-facing) |
| Config & inventory API | nginx (internal-facing) + Flask backend |
| Admin UI | nginx (external-facing, reverse-proxies to UI/API backend) |
| Kubernetes | k3s (external etcd datastore) |
| Cluster ingress / L4-L7 LB | haproxy |
| NAT / packet filtering | iptables |
| VIP failover | keepalived |
| Static asset sync between admin nodes | rsync (scheduled — images/favicon/etc. only, §4.3) |
| Postgres HA | Patroni (using etcd as DCS) |
| Application backend | Python + Flask |

### 2.1 etcd

Single etcd cluster on the admin nodes, shared by Patroni (as DCS) and
k3s (as external datastore via `--datastore-endpoint` + client certs).
Both are configuration-only integrations. etcd must be up before Patroni
or k3s during bootstrap/join (§4.2, §4.3).

---

## 3. Network design

- Operator selects a CIDR at install time, restricted to RFC1918 space.
- `.0` — network address.
- `.1` — the HA VIP (keepalived), single address. Every failover-requiring
  service (Postgres/Patroni leader, admin UI/haproxy, any other VIP-bound
  service added later) listens on this address, each on its own port. Kea
  and the internal-facing nginx bootstrap-hosting role (§8.9) are **not**
  behind this VIP — every admin node runs them active, same as Kea (§6.1).
  Trade-off: all VIP-bound services fail over together as a unit.
- `.2` - `.32` — fixed reservation for admin node host IPs (31 addresses).
  Not DHCP-served; assigned statically per admin node during install/join.
- `.33` onward — Kea DHCP pool for worker nodes, to the end of the CIDR.
- External interface: normal DHCP or static assignment from the upstream
  network, uplinked through the admin node's NAT/haproxy.

Layout is fixed/deterministic (not operator-configurable), computed
directly from the chosen CIDR.

---

## 4. Admin node install flow

### 4.1 Installer script

Single installer script, driven by CLI flags/config file for
non-interactive/scripted installs, with interactive prompts as fallback
for any required value not supplied.

1. Provision dedicated service account the stack runs as.
2. Install prerequisites (Kea, tftpd-hpa, Postgres, Patroni, etcd, k3s,
   haproxy, nginx, keepalived, rsync, iptables tooling).
3. Accept internal CIDR (validated as private-use space).
4. Accept initial admin-UI user credentials.
5. Accept Postgres data directory location.
6. Compute reserved addressing per §3 (`.1` VIP, `.2`-`.32` admin hosts,
   `.33`+ DHCP pool).
7. Accept **bootstrap new cluster** vs **join existing cluster** selection.
8. Accept target HA posture — **single node** or **3-node HA** (§6.2).
   Informational/validation only; doesn't change what's installed.

### 4.2 Bootstrap new cluster

1. Assign this node's static IP from the reserved admin block (`.2`).
2. Bring up etcd as a single-member cluster.
3. Install Postgres, initialize data directory at chosen location.
4. Initialize Patroni against the etcd DCS (single-member), create
   required schemas (Kea leases/hosts, inventory/app schema).
5. Configure Kea against the shared Postgres backend, this instance active.
6. Configure tftpd-hpa + nginx to serve iPXE binary/scripts/images on the
   internal interface.
7. Bring up k3s pointed at the external etcd cluster
   (`--datastore-endpoint`), this node as first control-plane member,
   `NoSchedule` taint applied — workloads do not run here by default.
8. Deploy admin UI (Flask backend + nginx front) as a host-level service,
   bind to external interface.
9. Configure haproxy for inbound traffic → cluster services.
10. Configure keepalived: VIP for Postgres/Patroni leader, VIP for admin
    UI/haproxy. No VIP for Kea (§6.1).
11. Configure iptables: NAT outbound (internal → external), inbound ACLs
    restricting what reaches haproxy's frontends, hard-block anything
    reaching the internal interface from external (§7).
12. Start Kea DHCP service on internal interface.

### 4.3 Join existing cluster

1. Assign this node's static IP from the reserved admin block (next free
   slot, `.3`-`.32`).
2. Join this node to the etcd cluster as a new member.
3. Join Postgres to the Patroni cluster (base backup / clone from current
   leader).
4. Join k3s as an additional control-plane member pointed at the same
   external etcd endpoint (`NoSchedule` taint applied, §4.2).
5. Configure Kea on this node against the same shared Postgres backend,
   active immediately (§6.1).
6. Set up scheduled rsync jobs pulling **static assets only** — iPXE
   images, favicon, and other files nginx serves as-is. Anything mutable
   (DHCP leases/hosts, app/inventory state, cluster objects) is available
   via Postgres/etcd/k3s and must **not** also be rsync'd.
7. Join keepalived VRRP instances (lower priority than existing members
   unless explicitly promoted).

---

## 5. Worker node flow

### 5.1 Boot and pre-config flow

1. **PXE boot** → iPXE chainloads from tftpd-hpa/nginx.
2. iPXE boots a vanilla Alpine kernel/initramfs/modloop (standard,
   unmodified Alpine netboot artifacts) with an `apkovl=` kernel parameter
   pointing at a small, generic overlay tarball hosted on the
   internal-facing nginx (§8.9) — Alpine's native diskless/netboot
   mechanism, no custom image build. The overlay contains network setup
   plus a single `local.d` hook that fetches and runs a script, using the
   same fetch-and-run pattern as step 5.
3. That hook fetches the **default discovery script** — served at a
   fixed, non-token URL, since every never-before-seen node fetches the
   same one — via the identical mechanism that later serves the real
   per-node bootstrap script (§5.3, §8.9). The default script:
   - POSTs host info to the admin/inventory API: primary NIC MAC address
     (§5.2), IP, disk layout, memory, CPU core count, CPU frequency, and
     any other MACs present.
   - Starts a `netcat` listener (`nc -l -p <port> -e /sbin/reboot`,
     wrapped in a loop to keep listening across connections if the local
     busybox build doesn't persist after one) as the reboot-callable
     endpoint.
4. Admin UI shows the node in a **pre-config** state. Operator sets: target
   boot image/OS, disk-to-mountpoint mapping, any other per-node config.
5. Admin backend renders a per-node bootstrap script (§5.3) and hosts it
   at a URL specific to that node, keyed by `node_id` (§5.2) — the URL
   itself uses a random, unguessable token rather than embedding
   `node_id` directly (§7).
6. Admin node connects to the diskless image's netcat listener, triggering
   the reboot.
7. Node reboots, iPXE this time hands it the operator-selected boot image,
   which on first boot fetches and runs the generated bootstrap script,
   joining it to k3s as a worker.

### 5.2 Node identity, lifecycle, and lost/forget handling

**Identity model.** Durable identity is an internal `node_id` (UUID),
assigned by the admin backend the first time a MAC address is seen that
doesn't match any known node. MAC address is the *recognition* attribute
used to look up `node_id` at boot time, not the identity itself, and it's
re-associable by the operator.

```
worker_nodes
  node_id       uuid        -- durable identity, primary key
  current_mac   macaddr     -- current recognition attribute, re-assignable
  label         text        -- operator-assigned name, optional
  status        text        -- 'pre_config' | 'active' | 'lost' | 'forgotten'
  hw_facts      jsonb       -- most recent reported disk/mem/cpu/other MACs
  pre_config    jsonb       -- target boot image/OS, disk-to-mountpoint map, etc.
  last_seen_at  timestamptz
  created_at    timestamptz
  updated_at    timestamptz

worker_node_mac_history
  node_id       uuid
  mac           macaddr
  associated_at timestamptz
  primary key (node_id, mac)
```

**Lost detection.**
- `pre_config` nodes: the netcat reboot listener can't double as a
  liveness probe (any connection triggers a reboot). Liveness is
  push-based: the discovery script periodically re-POSTs a heartbeat to
  the inventory API. A gap past a threshold transitions the node to
  `status='lost'`.
- `active` nodes: the admin backend watches k3s Node conditions;
  `NotReady`/`Unknown` persisting past a grace period transitions the
  node to `status='lost'` in `worker_nodes` — a summary layer distinct
  from k3s's own Node object.

**Re-association.** A MAC not present in any `worker_nodes.current_mac`
creates a new `pre_config` row as usual. The admin UI surfaces the
current `status='lost'` list (label, last-known `hw_facts`,
`last_seen_at`) alongside the new sighting; matching is a manual operator
decision. On confirmation ("this is actually node X"):

- The new sighting's MAC becomes `X`'s `current_mac`.
- `X.hw_facts` is updated with the freshest report.
- A row is appended to `worker_node_mac_history`.
- `X`'s prior `pre_config` is retained.
- `X.status` returns to `pre_config`; the placeholder row is deleted.

**Forget.** Confirming "forget" on a `status='lost'` node:

- Deletes its k3s Node object, if one exists.
- Releases any Kea host reservation tied to its MAC.
- Invalidates any outstanding bootstrap script token issued for it.
- Sets `status='forgotten'` (soft state, not a hard delete).

### 5.3 Bootstrap script generation

The generated per-node script (§5.1 steps 3 and 5) is a **Python script**,
assembled from a template that calls into a fixed library of idempotent
operations — `write_fstab(...)`, `install_package(...)`,
`set_hostname(...)`, `configure_network(...)`, `join_k3s(...)` — with
parameters filled in from that node's data.

Reuses §8's `config_templates` table: `app_name='bootstrap-script'`,
`app_version` is the target OS/OS-family identifier (`alpine`, others
later), template is Jinja2 source emitting the function-call sequence.
Data comes directly from `worker_nodes.pre_config` (§5.2).
`config_rendered`/`config_apply_status` don't apply here — a bootstrap
script is generated once per request and consumed once, not continuously
reconciled.

Multi-OS extension point: each target `app_version` needs its own
implementation of the operation library (e.g. `install_package` on
Alpine means `apk add`); the template and everything upstream of it stay
the same.

---

## 6. HA / failover behavior

### 6.1 Kea HA strategy

Kea's built-in HA hook (`libdhcp_ha.so`) is pairwise only. Design: all
Kea instances active simultaneously against the shared Postgres lease/
host backend, no HA hook loaded. No VIP needed — DHCP clients broadcast
and any listening instance can respond.

### 6.2 Quorum / HA posture

- etcd (shared by Patroni and k3s) determines fault tolerance: 1 member =
  none, 2 = worse than 1, 3 = tolerates 1 failure. Installer treats **1**
  and **3+ (odd)** as supported steady states; warns (doesn't block) on 2.
- HA is optional: a single admin node is a fully valid configuration
  (etcd/Patroni/k3s all single-member). The HA-posture prompt (§4.1 step
  8) is informational only.
- Postgres: Patroni manages leader election against etcd; keepalived's
  VIP for Postgres-dependent services follows the Patroni leader via
  Patroni's callback/health-check hook.
- Admin UI/haproxy: keepalived VIP on the external interface, standard
  VRRP priority failover.

---

## 7. Security notes

**Trust model**: the internal network is physically isolated — connected
only to admin nodes' internal NICs. Admin nodes are the router/firewall
boundary between the two networks.

- The worker node's pre-boot reboot listener is unauthenticated; iptables
  must confirm no forwarding rule bridges internal traffic to external.
- Per-node bootstrap script URLs use random, unguessable tokens rather
  than sequential IDs or a raw `node_id`/MAC in the path.
- k3s join tokens / etcd certs travel only over the internal interface.
- The external interface is the side that assumes a hostile network:
  haproxy frontends, the admin UI, and iptables inbound ACLs are the
  security boundary.

---

## 8. Configuration rendering pipeline (config-of-record for haproxy/keepalived/iptables/nginx)

Covers haproxy, keepalived, iptables, and the bootstrap-script-hosting
piece of nginx. Kea is excluded — it has its own shared Postgres backend
(§6.1). iptables and nginx use the same
`config_templates`/`config_data`/`config_rendered`/`config_apply_status`
tables and the same render→validate→apply→confirm loop as haproxy and
keepalived (`app_name='iptables'` / `app_name='nginx'`); §8.7 and §8.9
cover only what's different about each.

### 8.1 Runtime self-modification check

Neither haproxy nor keepalived rewrite their own config files at runtime:

- **haproxy**: runtime API (stats socket) changes are in-memory only, not
  persisted to disk; reload always reads from the file.
- **keepalived**: VRRP state (MASTER/BACKUP) is runtime-only.

Caveat: haproxy runtime-API state (e.g. maintenance-mode server disables)
is dropped on any reload triggered by this pipeline, since reload only
knows what's in the file.

### 8.2 Policy: admin UI is the only edit path

All configuration changes go through the admin UI. No supported path for
editing `haproxy.cfg` or `keepalived.conf` directly on a node. The
reconciliation loop (§8.5) overwrites out-of-band edits on the next pass.
No maintenance-window override.

Writes always route to the current Postgres/Patroni leader via the
Patroni-tracked VIP, regardless of which admin node serves the UI request.

### 8.3 Content-hash reconciliation, computed once at write time

- When the admin backend writes a `config_data` row, it renders the
  template against the new data for every `app_version` present in
  `config_templates` for that app, and stores the resulting hash(es) in
  `config_rendered` (§8.4).
- Each node's reconciliation pass looks up the precomputed hash for its
  own installed app version and scope, and compares it to the hash of its
  own live config file. Only on mismatch does it fetch `data`/`template`
  and render for real.

Hash is computed per `app_version`, not just per `config_data` row —
nodes on different app versions during a rolling upgrade may legitimately
expect different rendered output.

### 8.4 Schema

```
config_templates
  app_name      text        -- 'haproxy', 'keepalived'
  app_version   text        -- must match the installed app version exactly
  template      text        -- jinja2 source
  created_at    timestamptz
  primary key (app_name, app_version)

config_data
  app_name      text
  scope         text        -- 'global', or a node_id for per-node data
  data          jsonb
  updated_at    timestamptz default now()
  primary key (app_name, scope)

config_rendered
  app_name      text
  app_version   text
  scope         text
  hash          text        -- sha256 of template(app_version) rendered
                             -- with data(scope), computed at write time
  rendered_at   timestamptz
  primary key (app_name, app_version, scope)

config_apply_status
  app_name        text
  node_id         text
  applied_hash    text      -- hash of the config currently installed
  applied_at      timestamptz
  status          text      -- 'ok' | 'error'
  error_message   text
  primary key (app_name, node_id)
```

`config_rendered` is populated/refreshed by the admin backend on any
`config_data` change or new `app_version` template. Nodes only read it.

`config_apply_status` is informational for the admin UI only —
reconciliation always trusts its own fresh comparison.

`scope` handles haproxy-global vs. keepalived-per-node.

### 8.5 Node-side reconciliation (push via NOTIFY, poll as safety net)

One instance per `app_name` per node (§8.6), combining:

1. **On startup**: one full reconciliation pass immediately.
2. **`LISTEN` on a Postgres channel** (`config_changed`) that the admin
   backend `NOTIFY`s on every `config_data`/`config_rendered` write, with
   payload `(app_name, scope)`. On a notification relevant to this node
   (`scope='global'` or matches this node's `node_id`), run the
   reconciliation check for that app immediately.
3. **Periodic timer (~5 min)**, regardless of notifications, as a safety
   net for anything a dropped `LISTEN` connection could miss.

**Per-check logic**, for a given (app_name, scope):

1. Determine the installed app version on this node (cached; re-checked
   periodically), matched against `config_templates.app_version`.
2. Look up `config_rendered.hash` for (app_name, this app version, this
   scope). No fallback to a nearby version — if no row exists, fail
   (write `config_apply_status` with `status='error'`).
3. Hash the currently-installed config file's actual content ("file
   doesn't exist" = automatic mismatch). Compare to step 2's hash. Equal
   → done.
4. If different: fetch `config_data.data` and the matching
   `config_templates.template`, render into memory, write to a temp file
   on the same filesystem as the real config path.
5. Validate using the app's native config-test mode:
   - haproxy: `haproxy -c -f <tmpfile>`
   - keepalived: `keepalived -t -f <tmpfile>`
6. On success: atomically replace the real config (`rename()`), reload
   the service (`systemctl reload haproxy`; keepalived reload), update
   `config_apply_status` (`status='ok'`, new hash, `applied_at`).
7. On failure: leave the existing config untouched, write
   `config_apply_status` (`status='error'`, validator output).

Templates must render deterministically byte-for-byte for identical
input (no embedded timestamps, no unstable list/dict ordering), or step 3
will spuriously mismatch.

### 8.6 Daemon process model

One reconciliation daemon process per `app_name` per node —
`haproxy-reconciler`, `keepalived-reconciler`, `iptables-reconciler`,
`nginx-reconciler`, each its own systemd unit, running the same Python
daemon codebase (§8.5) parameterized by `app_name` at startup.

Only `iptables-reconciler` needs root/`CAP_NET_ADMIN`; the other three
run under a separate, more restricted service account. Each unit is
installed and enabled as part of the admin node bootstrap (§4.2/§4.3).

### 8.7 What's different about iptables

Same tables, same render→hash-compare→validate→apply flow as §8.3-8.5.

**Rendered format and native validation.** Template renders a full
`iptables-save`-format file (`*filter`, `*nat`, and other table sections
in one file; `iptables-restore` loads all of them in one atomic pass).
Native config-test: `iptables-restore --test` (parses/constructs without
committing; exit code 0 = valid). Needs root and any referenced kernel
modules (e.g. `ipset`) already loaded/available.

**Scope stays `global`** in the normal case. To reference a node's own
address, inject it as a local render-time variable (the node already
knows its own assigned IP, §4.1/§4.3) rather than creating per-node
`scope` rows.

**Rollback safety valve.** A bad iptables ruleset can cut a node off from
Postgres/etcd, severing the mechanism that would otherwise notice and fix
it. Process:

1. Before applying, save the currently-active ruleset locally via
   `iptables-save` to a pre-change backup file (local disk, not
   Postgres).
2. Render, validate (`--test`), apply via `iptables-restore`.
3. Attempt to reach Postgres/etcd (real connection attempt), retrying
   briefly (a few attempts over ~10-15 seconds).
4. Reachable → commit: update `config_apply_status` as usual (§8.5 step
   6).
5. Not reachable → immediately `iptables-restore` the local pre-change
   backup. Once connectivity is restored, write the failure to
   `config_apply_status` (`status='error'`).
6. If rollback also fails to restore connectivity: console/out-of-band
   recovery scenario.

### 8.8 Template versioning operational rule

Templates are keyed on exact installed `app_version`. Upgrading any app
in this mechanism requires a corresponding template row to exist before
the node's next render cycle, or step 2 of §8.5 fails loudly. Add/verify
the template row as part of the upgrade process, not after.

### 8.9 What's different about nginx

Same tables, same render→hash-compare→validate→apply flow as §8.3-8.6.
Covers the bootstrap-script-hosting piece of nginx's config only (§5.1,
§5.3) — not the external-facing admin UI proxy or iPXE image hosting
(§9).

**What's dynamic.** `config_data` holds the current allowlist of valid
bootstrap tokens (token → `node_id`); the template renders an nginx `map`
block plus a location block that rejects anything not on the list before
proxying to the Flask backend, which does the lookup and script
generation (§5.3).

**Native validation and reload**: `nginx -t`; `systemctl reload nginx`
(or `nginx -s reload`).

**No rollback safety valve needed** (unlike iptables, §8.7) — a bad nginx
config doesn't sever this node's own path back to Postgres.

**Scope is `global`, every admin node runs it active** — not behind the
VIP — same reasoning as Kea (§6.1): a worker's PXE/HTTP request may land
on whichever admin node's Kea instance answered its DHCP request.

---

## 9. Open decisions

1. Config-of-record map for what's left outside §8's mechanism, §5.2's
   `worker_nodes`/`worker_node_mac_history` tables, and §5.3's bootstrap
   script generation: etcd/k3s certs specifically.
2. Whether nginx's other roles (external-facing admin UI reverse proxy,
   iPXE image hosting) should move into §8's mechanism too, or stay
   conventionally configured.
3. Per-OS operation-library implementations (§5.3) beyond Alpine — v1
   targets Alpine only per §1.
4. Lost-detection thresholds (§5.2): heartbeat interval and
   missed-heartbeat count for `pre_config` nodes; grace period before an
   `active` node's `NotReady`/`Unknown` k3s condition transitions it to
   `status='lost'`.

---

## 10. Next steps

- Implement and test the iptables rollback safety valve (§8.7) in
  isolation first (e.g. in a VM/lab environment) before relying on it.
- Implement the lost-node heartbeat/watch logic (§5.2) and the admin UI
  flows for re-association and forget.
- Build the generic `apkovl` content and the default discovery script
  (§5.1 steps 2-3), and the Alpine operation-library implementation for
  §5.3's bootstrap-script templates.
- Sketch the etcd bootstrap/join sequencing in more detail (§4.2 step 2 /
  §4.3 step 2).
- Implement the four reconciliation systemd units (§8.6) from a shared
  Python daemon codebase, and how `config_apply_status` gets surfaced in
  the admin UI.
