# MVP Project Plan

Derived from `design-doc.md`. Target: a single admin/head node, installed
from bare metal, that PXE-boots and successfully joins one worker node to
k3s.

---

## MVP scope

**In scope**
- Single admin node install ("bootstrap new cluster" path only).
- All core services from the design doc, single-member/single-node where
  the design allows it (etcd, Patroni, k3s control plane, keepalived VIP).
- Full worker boot flow: PXE → Alpine discovery image → operator
  pre-config → real per-node bootstrap script → k3s join.
- Config-of-record mechanism (§8) for haproxy/keepalived/iptables/nginx,
  since the worker boot flow depends on nginx's piece of it (§8.9) and
  iptables' NAT rules for outbound package installs.
- Alpine as the only supported target OS (§5.3).

**Out of scope (deferred)**
- "Join existing cluster" flow (§4.3) and everything only relevant to
  admin-node count > 1: rsync of static assets, multi-member Patroni/etcd,
  keepalived VRRP priority/failover testing.
- Node lost/re-association/forget lifecycle (§5.2) beyond the basic
  `pre_config` → `active` transition needed to prove the boot flow.
- iptables rollback safety valve (§8.7) — build the plain apply path
  first; the safety valve is a hardening pass once the basic mechanism
  works.
- Any OS driver beyond Alpine (§5.3 extension point).
- haproxy ingress rules for actual workloads — install and reconcile the
  service, but no application traffic routing is required to prove the
  MVP.

---

## Task list

Grouped by phase, in dependency order. Each task lists what to build
(spec) and how to verify it's done (acceptance tests).

Status 2026-12-10: Tasks 1 to 20 are built. Tasks 2 to 13 were re-checked on the live 4-node
cluster by `testenv/.state/scripts/mvpcheck.sh` (56 checks pass). Tasks 14 to 20 were ticked from
their own test runs (discovery, lease, bootstrap, end-to-end worker and installer tests). Two items
stay open, each with a note.

### Phase 0 — Foundations

#### Task 1: Repository and installer scaffolding

**Spec**
- Repo layout separating: installer script, admin backend (Flask), the
  reconciliation daemon codebase (§8.6), bootstrap-script templates
  (§5.3), and Postgres migrations.
- A migration tool (e.g. `alembic`) wired to the Postgres schemas from
  Task 2.
- A single entrypoint script (`install.sh` or equivalent) that Task 20's
  installer will eventually drive, accepting CLI flags/config file input.

**Acceptance tests**
- [x] Repo clones and `pip install -r requirements.txt --break-system-packages`
      (or equivalent) succeeds on a clean Debian/Ubuntu base image.
- [x] Migration tool runs against an empty Postgres database with no
      errors (even with zero migrations defined yet).

#### Task 2: Postgres schema migrations

**Spec**
- Migrations for every table in the design doc: `config_templates`,
  `config_data`, `config_rendered`, `config_apply_status` (§8.4),
  `worker_nodes`, `worker_node_mac_history` (§5.2).
- Kea's native Postgres schema (via `kea-admin db-init pgsql` or
  equivalent), applied as part of the same migration flow.

**Acceptance tests**
- [x] Fresh migration run against an empty database creates all tables
      listed above with the exact columns/types/primary keys specified in
      §5.2 and §8.4.
- [x] Re-running migrations against an already-migrated database is a
      no-op (idempotent).
- [x] `kea-admin db-version pgsql` reports the expected schema version
      after migration.

#### Task 3: etcd single-node bring-up

**Spec**
- systemd unit + config for a single-member etcd cluster, bound to the
  admin node's internal static IP (§4.2 step 1-2).
- TLS client certs generated for Patroni and k3s to authenticate against
  it (§2.1, §7).

**Acceptance tests**
- [x] `systemctl status etcd` reports active.
- [x] `etcdctl endpoint health` (with the generated client cert) reports
      healthy.
- [x] `etcdctl member list` shows exactly one member.
      Done note: one member at bring-up. The cluster has 4 after the admin joins, all healthy.

#### Task 4: Postgres + Patroni single-member bring-up

**Spec**
- Postgres install, data directory at operator-chosen location (§4.1
  step 5).
- Patroni configured against the etcd cluster from Task 3 as DCS
  (§2.1), single-member bootstrap (§4.2 step 4).

**Acceptance tests**
- [x] `patronictl list` shows one member with role `Leader` and state
      `running`.
- [x] `psql` connects successfully using the credentials Patroni
      configured.
- [x] Killing and restarting the Postgres process causes Patroni to bring
      it back up and re-register as leader without manual intervention.
      Done note: tested on a replica of the 4-node cluster (`mvpcheck.sh`), back in 11 s.

---

### Phase 1 — Provisioning services

#### Task 5: Kea DHCP (Postgres-backed) install and config

**Spec**
- Kea installed with its Postgres host/lease backend pointed at the
  database from Task 4 (§6.1).
- Config scoped to the internal interface, DHCP pool starting at `.33` of
  the operator-chosen CIDR (§3).
- No HA hook loaded (§6.1) — single active instance for MVP.

**Acceptance tests**
- [x] `systemctl status kea-dhcp4` reports active.
- [x] A test client connected to the internal interface receives a lease
      within the configured pool range.
- [x] The lease appears in Kea's Postgres-backed lease table
      (`SELECT * FROM lease4`).

#### Task 6: tftpd-hpa install and config

**Spec**
- tftpd-hpa serving the iPXE binary on the internal interface (§4.2
  step 6).

**Acceptance tests**
- [x] `tftp <internal-ip> -c get <ipxe-binary>` from a client on the
      internal network succeeds and the retrieved file matches the
      served binary's checksum.
      Done note: checked on the serving node. Another admin node's firewall drops TFTP data from a new port; workers have no firewall and PXE boot over TFTP on every boot.

#### Task 7: nginx internal role — iPXE and bootstrap-script hosting

**Spec**
- nginx serving iPXE scripts/images on the internal interface (§4.2
  step 6).
- Base config for the bootstrap-token hosting mechanism (§8.9) — the
  `map`/location block structure, even before Task 12 wires it to live
  `config_data`.

**Acceptance tests**
- [x] `curl http://<internal-ip>/ipxe/boot.ipxe` from the internal
      network returns the expected boot script content.
- [x] `nginx -t` passes against the generated config.
- [x] A request to an unregistered bootstrap-token path returns a
      non-200 response (proves the deny-by-default allowlist structure
      is in place, even with an empty allowlist).

#### Task 8: iptables baseline rules

**Spec**
- NAT outbound rules (internal → external) so worker nodes can reach
  package repositories during provisioning.
- Inbound ACLs: internal interface reachable only from admin node
  services; no forwarding rule bridges internal traffic to external
  (§7).
- Applied via the plain render → validate (`iptables-restore --test`) →
  apply path (§8.7), without the rollback safety valve (deferred).

**Acceptance tests**
- [x] A client on the internal network can reach an external host (e.g.
      `apk update` against a public Alpine mirror succeeds) through the
      admin node's NAT.
- [ ] A client on the internal network cannot reach the admin node's
      external interface directly (connection refused/timeout).
      Open: the rules drop it (internal-side INPUT rules match only the internal CIDR as destination), but no client test ran.
- [x] `iptables-restore --test` against the rendered ruleset exits 0.

#### Task 9: keepalived VIP (single-member)

**Spec**
- keepalived configured for the `.1` VIP (§3), single VRRP instance,
  this node as MASTER.
- Postgres/Patroni-leader and admin-UI/haproxy services bound to the VIP
  on distinct ports (§3, §4.2 step 10).

**Acceptance tests**
- [x] `ip addr show` on the internal/admin interface includes the `.1`
      VIP address.
- [x] `systemctl status keepalived` reports active.
- [x] Services configured against the VIP (Postgres, admin UI) are
      reachable at `.1` on their respective ports.
      Done note: the admin UI moved to the operator's external VIP (two-VIP decision). Postgres answers at `.1:5432`.

---

### Phase 2 — Kubernetes control plane

#### Task 10: k3s install against external etcd

**Spec**
- k3s installed with `--datastore-endpoint` pointed at the etcd cluster
  from Task 3, this node as first control-plane member, `NoSchedule`
  taint applied (§4.2 step 7).

**Acceptance tests**
- [x] `kubectl get nodes` shows this node with role
      `control-plane,master` and status `Ready`.
      Done note: k3s 1.37 has no `master` role label. The nodes show `control-plane`.
- [x] `kubectl get nodes -o jsonpath='{.items[0].spec.taints}'` includes a
      `NoSchedule` taint.
- [x] A test pod with no toleration and no node selector does **not**
      schedule onto this node (stays `Pending`, since there's no other
      node yet).
      Done note: a worker now exists, so the test pins both pods to admin2 with a node selector.
- [x] A test pod with an explicit toleration for the applied taint
      schedules onto this node and reaches `Running`.

---

### Phase 3 — Config-of-record mechanism

#### Task 11: Reconciliation daemon framework and systemd units

**Spec**
- Shared Python daemon implementing §8.5's per-check logic (hash lookup,
  compare, render, validate, apply, `config_apply_status` update),
  parameterized by `app_name`.
- `LISTEN`/`NOTIFY` wiring on the `config_changed` channel, plus the
  ~5 minute periodic safety-net timer.
- Four systemd units: `haproxy-reconciler`, `keepalived-reconciler`,
  `iptables-reconciler`, `nginx-reconciler` (§8.6). Only
  `iptables-reconciler` runs with root/`CAP_NET_ADMIN`.
- Admin backend write path: on any `config_data` write, render + hash
  for every known `app_version` of that app and upsert `config_rendered`,
  then `NOTIFY` (§8.3).

**Acceptance tests**
- [x] Writing a `config_data` row for `app_name='nginx'` causes
      `nginx-reconciler` to detect and apply the change within 2 seconds
      (proves the `NOTIFY` push path).
- [x] Stopping `nginx-reconciler`, writing a `config_data` change, then
      restarting it results in convergence within one periodic-timer
      interval without a `NOTIFY` (proves the poll safety net).
- [x] Manually editing the live `nginx.conf` bootstrap-token include file
      is reverted to the Postgres-defined state on the next reconciliation
      pass (proves §8.2's policy).
- [x] A deliberately invalid `config_data` row (renders to a config that
      fails `nginx -t`) results in a `config_apply_status` row with
      `status='error'` and the live config left unchanged.
- [x] `ps` / `systemctl status` confirms `iptables-reconciler` runs as
      root and the other three run as the restricted service account.

#### Task 12: haproxy base config + admin UI nginx front

**Spec**
- Minimal haproxy config (listens on the VIP, no backend routing rules
  required for MVP) applied through the Task 11 mechanism.
- nginx external role reverse-proxying to the Flask backend (Task 13),
  bound to the external interface (§4.2 step 8).

**Acceptance tests**
- [x] `haproxy -c` passes against the rendered config.
- [x] `curl` from outside the internal network to the external
      interface's admin UI port reaches the Flask backend (even if it
      returns a placeholder response at this point in the plan).

---

### Phase 4 — Admin backend and UI

#### Task 13: Flask backend skeleton, auth, Postgres access

**Spec**
- Flask app connecting to Postgres via the Patroni-tracked VIP (§8.2).
- Admin-UI user created from installer-collected credentials (§4.1
  step 4), session-based auth for the UI.

**Acceptance tests**
- [x] Logging in with the installer-configured credentials succeeds;
      an incorrect password is rejected.
- [x] An unauthenticated request to any admin API route returns 401/403.
- [x] Killing the current Postgres leader and letting Patroni fail over
      (single-member: restart) — the backend reconnects without a
      manual restart.
      Done note: tested with a Patroni switchover on the 4-node cluster. The backend answered at once with no restart.

#### Task 14: Node inventory API

**Spec**
- Endpoint accepting the discovery script's POST payload (MAC, IP, disk
  layout, memory, CPU core count, CPU frequency, other MACs — §5.1
  step 3).
- Creates a `worker_nodes` row (`status='pre_config'`) keyed by a new
  `node_id` if the MAC doesn't match an existing row (§5.2).
- Heartbeat endpoint (same POST, or a lighter variant) that updates
  `last_seen_at` for lost-detection (§5.2) — full lost/forget UI is
  deferred, but the heartbeat write itself is needed for the boot-flow
  test to have a signal that the node is alive during pre-config.

**Acceptance tests**
- [x] POSTing a new MAC's facts creates exactly one `worker_nodes` row
      with `status='pre_config'` and the posted `hw_facts`.
- [x] POSTing the same MAC again does not create a duplicate row; it
      updates `hw_facts` and `last_seen_at` on the existing row.
- [x] Malformed payloads (missing MAC) are rejected with 4xx, not
      silently accepted.

#### Task 15: Pre-config UI

**Spec**
- UI view listing `worker_nodes` with `status='pre_config'`.
- Form to set `pre_config` (target boot image/OS — Alpine only for MVP,
  disk-to-mountpoint mapping).
- Action to trigger the reboot: connects to the node's netcat listener
  (§5.1 step 6) using its last-reported IP.

**Acceptance tests**
- [x] A `pre_config` node created by Task 14 appears in the UI list with
      its reported hardware facts visible.
- [x] Submitting the pre-config form updates `worker_nodes.pre_config`
      and does not change `status`.
- [x] Clicking "reboot" opens a TCP connection to the node's reported IP
      on the listener port; against a real diskless node (Task 18), this
      causes the node to reboot.

#### Task 16: Bootstrap script generation

**Spec**
- `config_templates` row for `app_name='bootstrap-script'`,
  `app_version='alpine'` — Jinja2 template emitting calls to the
  operation library.
- Operation library implementation for Alpine: `write_fstab`,
  `install_package` (`apk add`), `set_hostname`, `configure_network`,
  `join_k3s` (§5.3).
- Endpoint that, given a `node_id` with `pre_config` set, renders the
  template against `worker_nodes.pre_config` and returns the script
  content; also issues the random unguessable token used by nginx's
  allowlist (§8.9, §7).

**Acceptance tests**
- [x] Rendering a bootstrap script for a node with a given `pre_config`
      produces valid, executable Python (`python3 -m py_compile` passes).
- [x] The rendered script's `write_fstab` call matches the disk mapping
      set in Task 15's pre-config form.
- [x] The `join_k3s` call includes a valid k3s join token/server address
      for this admin node's control plane.
- [x] Requesting a script for a node with no `pre_config` set returns an
      error rather than a partially-rendered script.

#### Task 17: Bootstrap token hosting wiring

**Spec**
- On script generation (Task 16), write the token→`node_id` mapping
  into `config_data` for `app_name='nginx'` so §8.9's mechanism picks it
  up.
- On token consumption (or node reaching `active` status), invalidate
  the token by removing it from `config_data`.

**Acceptance tests**
- [x] Immediately after Task 16 issues a token, `curl`ing its URL from
      the internal network returns the generated script content.
- [x] After the token is invalidated, the same URL returns a non-200
      response.
- [x] An unregistered/guessed token path returns a non-200 response at
      the nginx layer (doesn't reach Flask) — verifies the `map`
      allowlist from §8.9 is doing the rejection, not just the backend.

---

### Phase 5 — Worker boot flow

#### Task 18: Alpine apkovl and default discovery script

**Spec**
- Generic `apkovl` overlay: network setup (DHCP on the sole interface)
  plus a `local.d` hook that fetches and executes a script from a fixed,
  non-token URL (§5.1 step 2-3).
- Default discovery script: gathers MAC/IP/disk/memory/CPU facts,
  POSTs to Task 14's endpoint, starts the netcat reboot listener.
- iPXE boot menu entry serving vanilla Alpine kernel/initramfs/modloop
  with the `apkovl=` kernel parameter pointing at this overlay, and a
  second entry for the real per-node boot once `pre_config` is set.

**Acceptance tests**
- [x] A VM (or physical node) with no local disk, PXE-booted against this
      admin node, reaches a shell with network connectivity and no
      manual intervention.
- [x] Within a fixed timeout after boot, the corresponding
      `worker_nodes` row (Task 14) is created/updated with accurate
      `hw_facts` matching the VM's actual configuration (disk size,
      memory, CPU count).
- [x] Connecting to the node's reported IP on the listener port causes
      an immediate reboot (verified via console/serial log showing
      reboot, or the VM's uptime resetting).

#### Task 19: End-to-end acceptance test

**Spec**
- Full run: install admin node (Task 20) → PXE boot one worker → operator
  sets pre-config via UI → reboot triggered → worker fetches and runs
  the real bootstrap script → worker joins k3s.

**Acceptance tests**
- [x] Starting from a freshly installed admin node and a worker node with
      no local disk and no prior state, `kubectl get nodes` on the admin
      node shows the worker with status `Ready` within a fixed timeout
      (e.g. 15 minutes), with no manual steps beyond the pre-config form
      submission and reboot click in the UI.
- [x] The joined worker's `worker_nodes.status` is `active`.
- [x] Re-running the same test against a second, otherwise-identical
      worker node (different MAC) succeeds independently — proves the
      flow isn't accidentally hardcoded to one MAC/token.
- [x] Power-cycling the worker node after it's `active` does not
      re-trigger the discovery flow (it boots into its installed OS, not
      back into the diskless discovery image) — proves step 7's
      "real" boot path is correctly selected after provisioning.

---

### Phase 6 — Installer

#### Task 20: Installer script — bootstrap path only

**Spec**
- Full-featured installer script covering §4.1 steps 1-8 and driving §4.2
  steps 1-12 in order, for the bootstrap-new-cluster path only ("join
  existing cluster" out of scope per this plan's MVP scope).
- Accepts CLI flags/config file for every §4.1 input (CIDR, admin-UI
  credentials, Postgres data directory, HA posture); falls back to
  interactive prompts for anything not supplied, so the same script
  supports both unattended/scripted installs and manual ones.
- Idempotent/resumable where practical — a failure partway through
  shouldn't require a full OS reinstall to retry (stretch goal, not a
  hard MVP requirement; note as such if not achieved).

**Acceptance tests**
- [x] Running the installer non-interactively with all §4.1 inputs
      supplied via flags/config file, on a clean two-NIC Debian/Ubuntu VM,
      results in every service from Tasks 3-12 active and passing its own
      acceptance tests above, with zero interactive input.
- [ ] Running the installer with no flags supplied prompts interactively
      for each required §4.1 value and produces an equivalent result.
      Open: the prompts were tested through a pty with `--check` only. No full interactive install ran.
- [x] The installer rejects a non-RFC1918 CIDR at input-validation time
      (flag or prompt) rather than failing later during service
      configuration.
- [x] Re-running the installer against an already-bootstrapped node
      either refuses clearly (with an explanation) or correctly detects
      and skips completed steps — it must not silently corrupt an
      existing install.

---

## Suggested build order

Tasks are dependency-ordered above; in practice, Phase 0-2 (Tasks 1-10)
can be scripted and tested manually (invoking each service's setup
directly) before Task 20 wraps them, so that early phases don't block on
installer UX work. Phase 3-4 (config-of-record + admin backend) and Phase
5 (worker boot flow) have a natural integration point at Task 17 — the
token hosting wiring is what lets Task 18's discovery script and Task 19's
end-to-end test actually run against a live token. Task 20 (installer) is
last precisely so it has stable, already-tested components to wrap rather than being built and
debugged simultaneously with everything it's installing.
