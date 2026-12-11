# Join Path Plan

Derived from design doc 4.3 and the Ansible installer (`specs/ansible-refactor-plan.md`, done
2026-12-07). Target: the operator runs `install.sh --mode join` on a new node with a join command
from the admin UI, and the node becomes the second or third admin node of a running cluster. After a join, any admin node can fail and the VIPs, Postgres, k3s, DHCP and worker boot
keep working on the others.

---

## Why the current code cannot join

| Area | Current state | What a join needs |
|---|---|---|
| Secrets | Each node generates its own (`common/tasks/secret.yml`) | One set, shared by every admin node |
| etcd | Single member, its own CA | New member added to the existing cluster, cert from the shared CA |
| Patroni, k3s | Point at one etcd endpoint (`internal_ip:2379`) | List every etcd member, or one etcd failure stops them |
| Internal VIP | keepalived holds `.1` by VRRP priority only | `.1` follows the Patroni leader (design doc 6.2), or writes go to a replica |
| iptables data | One `global` row with interface names | Per-node rows: interface names can differ between nodes |
| Address | Wrapper assigns `.2` | Next free slot in `.3` to `.32`, recorded where every admin node sees it |
| Run model | Play runs on `localhost` only | Play runs on every admin node: the joiner and the nodes whose configs change |

---

## Join flow (token approach, like `kubeadm join`)

1. The operator clicks "add admin node" in the admin UI on any existing admin node.
2. The backend reserves the next free address in `.3` to `.32` and creates a join token: random,
   bound to the first host that uses it, valid 15 minutes, stored as a hash. The UI shows one command:
   `install.sh --mode join --peer 10.x.x.2 --address 10.x.x.3/24 --pubkey 'ssh-ed25519 ...' --token T`
   (`--peer` is the address of the node that issued it, `--pubkey` the appliance SSH public key).
3. The operator runs that command as root on the new node. The wrapper validates the inputs,
   assigns the internal address, and adds the public key to root's `authorized_keys` with
   `from="<admin block>"`. The key comes from the command, so no port listens for it.
4. The wrapper calls `POST /admin-join/request` on the peer's internal nginx with the token, its
   hostname, its address and its SSH host key.
5. The backend checks the token and records a join request. It never reads a secret.
6. The admin UI shows the request: hostname, address and SSH host key fingerprint. The operator
   confirms it (decision 4). The wrapper prints the same fingerprint, so the operator can compare.
7. `k8s-admin-join`, a root service on the peer, picks up the confirmed request, pins the host key in
   `known_hosts`, and runs `site.yml` over SSH against every admin node, the new one included.
8. The wrapper polls `GET /admin-join/status` with the token and prints progress and the result.

The token authenticates the new node to the cluster. The public key in the command lets the
cluster reach the new node, and the operator carried it over a channel the network cannot change.
The new node never gets SSH access to an existing node, so it never holds root on the cluster
before the controller has configured it.

A failed join can run again: the token stays valid for the same SSH host key until it expires.

---

## Decisions

Decided 2026-12-07 (the user took the recommendation on each).

1. **Where the admin node list lives.** A new Postgres table `admin_nodes` (node id,
   hostname, internal IP, VRRP priority, joined at). Every admin node can read it, so any of them
   can issue the next join, and the admin UI can show it.
2. **Worker boot files on the joiner.** Design doc 4.3 step 6 says rsync of static assets.
   The joiner downloads Alpine files from an existing node's internal nginx
   (`/ipxe/alpine/...`, already served), so every node serves the same Alpine release. No rsync
   key and no new daemon. A periodic sync job comes later only if drift becomes a problem.
3. **Test network.** Two admin VMs need one shared internal segment and one shared external
   segment (VRRP for the external VIP). `vde_switch` carries the internal segment (QEMU has the
   `vde` backend, `vde_switch` is installed, no root). macOS vmnet carries the external
   segment through `socket_vmnet` (Homebrew root service, socket group `staff`). QEMU runs
   unprivileged through `socket_vmnet_client`. Subnet `192.168.105.0/24`, gateway and DNS `.1`.
4. **Operator confirms each join.** The controller pushes only after the operator confirms the
   requesting hostname and SSH host key in the admin UI. One click per join closes the token
   theft gap (see Risks).

---

## Design rules (added to the refactor plan's rules)

1. **One controller per run.** The admin node that issued the join token is the controller.
   Its `k8s-admin-join` service reads `admin_nodes`, builds the inventory, and runs the play on
   every admin node, the controller itself with a local connection.
2. **The backend stays unprivileged.** It validates tokens and records requests in Postgres. The
   root service `k8s-admin-join` does the work, the same split as the backend and the
   iptables reconciler.
3. **The appliance SSH key is a shared secret.** One key pair per cluster, copied to every admin
   node, so any admin node can be the controller. Its public key is authorized only from the
   internal admin block.
4. **Secrets come from the controller.** `secret.yml` creates a secret on the controller when it
   is missing, then copies it to the target host. The single-node bootstrap keeps working: there
   the controller and the target are the same host.
5. **Certificates are issued on the controller.** The etcd CA key never leaves the controller's
   secrets directory. Leaf certs for a new member are issued there and copied.
6. **Membership changes are serial.** Roles that restart etcd, Patroni or k3s run with
   `serial: 1` across admin nodes, and each node waits for health before the next one starts.
7. **A failed join leaves the cluster as it was.** etcd adds the joiner as a learner first, which
   does not count for quorum, and promotes it only after it has synced.

---

## Task list

Each task ends with its acceptance tests. Tests run in the QEMU test environment.

#### Task J0: Test environment for several admin nodes

- `testenv.sh` gets an internal `vde_switch` that the admin VMs and the worker share, in place
  of the point-to-point TCP socket. Several workers can then run at once.
- A second admin VM (`ADMIN=2 testenv.sh up`), own disk, fixed external address
  `192.168.105.12` (admin N gets `.1N`), SSH there, MAC `52:54:00:00:01:02`.
- External segment per decision 3. Test external VIP `192.168.105.250`; the host reaches it
  directly, so the host port forwards are gone.

Acceptance tests
- [x] admin1 and admin2 reach each other on the internal and the external segment.
- [x] A worker PXE boots while both admin VMs run. The single-node install still passes.

#### Task J1: Admin node record, join tokens and controller service

- Migration 0005: tables `admin_nodes` and `admin_join_tokens` (token hash, reserved address,
  created by, expires at, SSH host key of the first request, state). The bootstrap path inserts
  the first node (`.2`).
- Appliance SSH key pair, generated once on the bootstrap node (design rule 3).
- Admin UI: "add admin node" reserves an address, creates a token and shows the join command.
  A pending request shows hostname, address and host key fingerprint with a confirm button.
- Internal nginx: `POST /admin-join/request` and `GET /admin-join/status`, internal listener only.
  The external listener returns 404 for `/admin-join/`.
- Root service `k8s-admin-join`: reads confirmed requests (`LISTEN` plus a poll), pins the host key,
  builds the inventory from `admin_nodes`, runs `site.yml`, writes progress and the result back.
- Internal address assignment moves from the wrapper into a `network` role, so it runs per host.

Acceptance tests
- [x] A single-node bootstrap still passes and records itself in `admin_nodes`.
- [x] An expired, wrong or used token is refused, and no request is recorded.
- [x] A second request with the same token from a different host key is refused.
- [x] Nothing is pushed until the operator confirms the request in the admin UI.
- [x] `/admin-join/` returns 404 on the external VIP.

Done 2026-12-07. Choices made during J1: the request also carries the joiner's internal interface
name (the play needs it per host, `admin_nodes.internal_iface`). A retry after a failed join returns
to `requested` and needs a new confirmation. `common` stops a host with `mode=join` until J2 to J5,
so a confirmed join now fails on the joiner with nothing changed there. Test: `testenv/.state/scripts/j1test.sh`.

#### Task J1b: Join wrapper on the new node

- `install.sh --mode join --peer ADDR --address ADDR/PREFIX --pubkey KEY --token T`.
  Validation: the address is inside the reserved admin block, the peer answers, two NICs, no
  earlier install on this node.
- Assigns the address, installs the key with `from="<admin block>"`, makes sure sshd listens on
  the internal address, sends the request, polls the status, prints the result.
- `--check` validates and checks the token without using it.

Acceptance tests
- [x] `--mode join --check` validates everything and changes nothing on either node.
- [x] A join to a node that already belongs to a cluster is refused.
- [x] The new node's `authorized_keys` entry carries the `from=` restriction.

Done 2026-12-08. The wrapper is `installer/join.sh`, sourced by `install.sh`. `--check` adds the
address for the token check and removes it after. The request takes `"check": true` and records
nothing. The wrapper refuses a node with `install/inputs` (bootstrap) or `install/joined`. It checks
sshd with `sshd -T` (root login by key, port 22 on the address) and stops with a message; it does
not edit the sshd config. The join service reports the `fatal:` lines of the play.
Test: `testenv/.state/scripts/j1btest.sh`, full run from clean disks: `fulltest.sh`.

#### Task J2: Shared secrets and PKI

- `common/tasks/secret.yml` creates on the controller and copies to the target (design rule 2).
- The etcd role issues leaf certs on the controller (design rule 3).
- k3s server token (`/var/lib/rancher/k3s/server/token`) is copied from the controller for the
  server join. The agent token and every database password are shared the same way.
- The backend session key and the admin UI TLS cert are shared, so a VIP failover keeps sessions
  and shows the same certificate.
- The appliance SSH key pair is copied to every admin node.

Acceptance tests
- [x] A re-run on a single node still reports `changed=0` (the copy is a no-op on the controller).
- [x] After a join, every secret file is identical on both nodes. The CA key exists only on the
      node that created it.

Done 2026-12-08. The controller is `join_controller` (set by the join service) or the node itself.
Shared files go through `common/tasks/controller_file.yml`, a byte-exact `copy src=` (the play
always runs on the controller). Database writes go to the leader through the internal VIP as the
Postgres superuser, once per play. install.sh stages the repo at `/opt/k8s-appliance/repo`.

#### Task J3: etcd membership

- On the controller: `etcdctl member add NAME --peer-urls=https://IP:2380 --learner`.
- On the joiner: `ETCD_INITIAL_CLUSTER_STATE=existing` and the full member list, then start.
- Wait for the learner to catch up, then `etcdctl member promote`.
- Patroni `etcd3.hosts` and k3s `datastore-endpoint` list every member, on every node. The
  existing nodes pick up the change with a serial restart (design rule 4).
- The wrapper warns at two members (worse fault tolerance than one, design doc 6.2).

Acceptance tests
- [x] `etcdctl member list` shows both members started. `endpoint health` passes on both.
- [x] A joiner that fails to start leaves the existing member healthy (learner does not count).
- [x] With three members, stopping one leaves etcd, Patroni and k3s working.

Done 2026-12-08 (`testenv/.state/scripts/j3fail.sh`). With etcd peer traffic of admin4 dropped in
both directions, the join failed at the etcd start. The 3 voting members stayed healthy, admin4
stayed an unstarted learner, and an admin1 re-run reported `changed=0`. A retry with the same token
joined admin4 as the 4th voting member.

#### Task J4: Patroni replica and leader-following VIP

- Patroni on the joiner with the same scope: it clones the leader with a base backup.
- keepalived `VI_INTERNAL` gets a track script on Patroni's REST API (`GET /primary` on port 8008),
  so `.1` moves to the node that holds the Postgres leader. Template change in
  `templates/config/keepalived.j2`, data per node scope.
- `VI_EXTERNAL` keeps plain VRRP priority. Joiners get a lower priority than existing members
  (design doc 4.3 step 7), stored in `admin_nodes`.

Acceptance tests
- [x] `patronictl list` shows one leader and one replica in `streaming` state.
- [x] `patronictl switchover` moves `.1` to the new leader within 10 seconds.
- [x] Stopping the leader node promotes the replica, and Kea, the backend and the reconcilers
      reconnect through `.1`.

Done 2026-12-08. keepalived runs right after Patroni. `VI_INTERNAL` tracks `/primary` with curl
(`script_user root`: keepalived 2.2.7 kills its own `-t` with `nobody`). Switchover moved `.1` in
3 to 4 seconds. Patroni 3.0.2 lists a streaming replica as `running`. The tests read
`pg_stat_replication` on the leader instead.

#### Task J5: k3s second server and per-node config

- k3s on the joiner: `server: https://<internal VIP>:6443`, shared server token, same external
  etcd, `NoSchedule` taint.
- iptables data moves from `global` to per-node scope, because interface names can differ.
  The reconciler already supports per-node scope (keepalived uses it).

Acceptance tests
- [x] `kubectl get nodes` shows both admin nodes `Ready` with the taint.
- [x] Both nodes report `ok` for all four reconcilers, each with its own interface names.

Done 2026-12-08. A joined server keeps the controller's token and k3s version.

#### Task J6: Per-node services on the joiner

- Kea, tftpd-hpa, internal nginx, backend, reconcilers and node sync run on the joiner as on the
  first node. Kea is active on both, with the shared lease backend (design doc 6.1).
- Worker boot files come from an existing node's internal nginx (decision 4).
- `node_sync` runs on every admin node. Its updates are idempotent, so two writers are safe.

Acceptance tests
- [x] A worker gets a lease and boots with only the joiner running.
- [x] Both nodes serve byte-identical `boot.ipxe`, manifest and apkovl.

Done 2026-12-08. `boot.ipxe` differs per node: each node chains to its own address. The manifest,
apkovl and kernel are byte-identical. The lease test ran with admin1 powered off (worker 2 booted
from admin2 and admin3). With only one node of three running, etcd has no quorum.

#### Task J7: Failover acceptance

- Join admin2, then admin3. Run the Task 19 worker flow.
- Stop admin1 (power off). Check: both VIPs move, Patroni promotes, the admin UI login works on
  the external VIP, a new worker joins, existing workers stay `Ready`.
- Start admin1 again. It rejoins as a replica without operator action.
- Re-run `install.sh` on any node: `changed=0` on every node.

Acceptance tests
- [x] All checks above pass with three admin nodes.
- [x] With two admin nodes, the wrapper warns about etcd quorum, and the install still works.

Done 2026-12-08 (`testenv/.state/scripts/failtest.sh`). admin1 off: admin3 became the Patroni
leader with `.1`, admin2 took the external VIP (priority 140). A joined node records its install
inputs, so `install.sh` re-runs on it. All three nodes re-ran with `changed=0`.

---

## Out of scope

- Removing an admin node (etcd member remove, Patroni and k3s cleanup). Next plan.
- Replacing a dead admin node with the same address.
- A join without the admin UI (CLI token issue). The backend API can serve one later.
- A listener on the new node that accepts a pushed key. Rejected: the first client to connect
  would get root on the new node, and workers share the internal segment.

## Risks

- **Two-member etcd.** Losing either member stops etcd, Patroni and k3s. Mitigation: learner
  join, the warning, and docs that recommend going straight to three.
- **VIP and leader mismatch.** If the track script fails open, services write to a read-only
  replica. Mitigation: J4 test with a switchover, and the reconcilers report errors on failed writes.
- **SSH trust between admin nodes.** A compromised admin node can reach the others as root. They
  already share every secret, so this adds little. The key is limited to the internal admin block.
- **Join token theft.** A stolen token lets a host on the internal segment pose as the new node
  and receive every cluster secret. Mitigation: 15 minute expiry, one host key per token, and the
  operator confirms the hostname and host key fingerprint before the push (decision 4).
- **k3s token mismatch.** k3s keeps its tokens in etcd. A server started with a different
  `agent-token` or `token` runs once, then fails every later start ("cred/passwd newer than
  datastore"). J2 copies both tokens unchanged. The `k3s_server` role refuses an agent token that
  differs from the running cluster's.
- **Test environment.** Three admin VMs and a worker under TCG need about 10 GB of RAM.
