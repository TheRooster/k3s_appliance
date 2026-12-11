# Deprovision plan: remove a worker or an admin node

Follows `join-path-plan.md`, which listed admin node removal as the next plan. Covers design doc
5.2 "Forget" for workers, changed by the decisions below.

## Decisions (user, 2026-12-08)

1. A deprovisioned worker's row is deleted. If its MAC boots again, discovery creates a new node
   with a new UUID.
2. Worker data disks are left as they are. A later pre_config can format them.
3. Admin removal handles a live node (graceful) and a dead node (forced, cleanup on the remaining
   nodes only).
4. An active worker is stopped with a privileged Kubernetes Job on that node that runs `poweroff`
   on the host. The node stays off.
5. The etcd CA key is copied to every admin node, like the other shared secrets (user,
   2026-12-09). Goal: survive the loss of any node, admin1 included. Root on any admin node
   already has full etcd access, every shared secret and root SSH to the other admin nodes, so the
   extra copies add little exposure. Any admin node can then act as controller.

## Design rules

1. One operation runs at a time. Joins and removals share one queue on the controller, so a
   removal never runs during a join.
2. The executor is the root service `k8s-admin-join` on the controller. It already runs plays
   with the appliance SSH key and has the k3s admin kubeconfig. The unit keeps its name. The
   controller is the node whose backend took the request, except for the removal of that node
   itself (see Admin node removal).
3. The backend only records requests and checks preconditions. It runs nothing as root.
4. Every step is safe to repeat. A failed operation is retried by the operator with the same
   request, and steps that already ran are no-ops.
5. Refusals are checked twice: in the backend at request time and in the service before it starts.

## Operation queue

Migration 0006 adds `node_ops`:

```
node_ops
  op_id        identity primary key
  kind         text   -- 'remove_worker' | 'remove_admin'
  target       text   -- worker node_id (uuid text) or admin node_id (hostname)
  force        bool   -- remove_admin only: the node is dead, skip node-side steps
  controller   text
  state        text   -- 'requested' | 'running' | 'done' | 'failed'
  progress, message, created_by, created_at, updated_at
```

A partial unique index allows one op per target in `requested` or `running`. The backend sends
`NOTIFY admin_join` with the controller id, the channel the service already listens on. The
service takes confirmed joins and requested ops in creation order, one at a time.

## Worker deprovision

`POST /api/nodes/<id>/deprovision` (login required). Steps in the service:

1. `active` worker with a k3s Node: cordon, then `kubectl drain --ignore-daemonsets
   --delete-emptydir-data --timeout 300s`. A drain timeout fails the op. The operator can retry.
2. Create the Job `appliance-poweroff-<short id>` in namespace `kube-system`: `nodeName` set to
   the node (bypasses the cordon), `hostPID`, privileged, tolerates every taint, runs
   `nsenter -t 1 -m -u -i -n -p -- poweroff`. Image from the installer setting
   `poweroff_image` (default `docker.io/library/busybox:stable`).
3. Wait until k3s reports the node `NotReady` or `Unknown` (limit 5 minutes).
4. Delete the Node object, the secret `<hostname>.node-password.k3s` and the Job.
5. Delete the node's Kea lease (`lease4` row by hardware address) and revoke its bootstrap tokens.
6. Delete the `worker_node_mac_history` rows and the `worker_nodes` row.

A `pre_config` worker runs no k3s, so steps 1 to 4 are skipped. If it is still powered on, it
keeps its discovery OS until it reboots, then appears as a new node.

## Admin node removal

`POST /api/admin-nodes/<id>/remove` with `{"force": false}` or `{"force": true, "confirm":
"<hostname> is powered off"}`.

Controller: the node whose backend took the request. When the target is that node (it holds the
external VIP), the backend picks another admin node as controller: the one with the highest VRRP
priority, which also takes the external VIP in step 1.

Refused when:
- The target is the last admin node.
- `force` is false and the target does not answer on SSH, or `force` is true and it does.
- `force` is true and the remaining voting etcd members are not a majority of the current members
  (no quorum to run `member remove`).
- A join or another op is `running`.

Live removal (force false), in the service:

1. Lower the target's keepalived priority to 0 and stop keepalived on it. Both VIPs move.
2. If the target leads Patroni, `patronictl switchover` to the healthiest replica. Wait for `.1`
   on the new leader.
3. `kubectl drain` and delete the target's k3s Node and node-password secret. Stop k3s on it.
4. Stop Patroni on the target. Patroni drops its replication slot when its member key expires.
5. `etcdctl member remove` from the controller. Stop etcd on the target and move its data dir aside.
6. Stop and disable the appliance services on the target: kea, tftpd-hpa, nginx, backend,
   reconcilers, node sync, haproxy, admin join. Remove the secrets, the etcd PKI, the appliance
   SSH key and its `authorized_keys` line, and `install/` state. The target can then join again.
7. Delete the target's `admin_nodes` row and its per-node config and `config_apply_status` rows.
8. Run site.yml on the remaining nodes. It rewrites the etcd, Patroni, k3s and keepalived member
   lists, which come from `etcdctl member list` and `admin_nodes`.

Forced removal (force true) runs steps 5 (member remove only), 3 (Node delete only), 7 and 8. The
operator confirms the node is powered off: a partitioned node that is still running could hold a
VIP. The dead node must be wiped before it is used again.

## Tasks

#### Task D0: Operation queue
- Migration 0006, `node_ops` table and grants (backend: SELECT, INSERT; service: SELECT, UPDATE).
- The service takes ops and joins from one ordered queue. `fail_interrupted` covers ops too.

Acceptance tests
- [x] Two ops for the same target: the second request gets 409.
- [x] An op requested during a running join starts after the join ends.

Done 2026-12-08 (`testenv/.state/scripts/d0test.sh`). The 409 check ran at the database level: the
unique index `node_ops_one_open` refuses the second open op. The API endpoints come with D1 and D2.
An op of a kind without a handler fails with "operation <kind> is not implemented".

#### Task D1: Worker deprovision
- API, service steps, `poweroff_image` setting, UI button with a confirm dialog.

Acceptance tests
- [x] An active worker with a test pod: the pod is evicted, the VM powers off, and the Node,
      node-password secret, lease, tokens and rows are gone.
- [x] A `pre_config` worker: rows, lease and tokens are gone.
- [x] Booting the same MAC again creates a new node with a new UUID, and it joins k3s.
- [x] A drain that cannot finish (a pod with a PodDisruptionBudget of 0) fails the op. The
      worker stays in place.

Done 2026-12-09 (`testenv/.state/scripts/d1test.sh`, STAGE=preconfig resumes). Kea's delete trigger
on `lease4` updates its statistics tables, so the role grants on every `lease4%stat%` table it
finds. An SQL error inside an op fails the op with the error text. The poweroff Job pulled
`busybox:stable` on the worker without trouble.

#### Task D1b: etcd CA key on every admin node
- The etcd role copies `ca.key` with the other PKI files to every admin node (`controller_file`).
  A re-run on an existing cluster copies it to the nodes that joined before this change.
- The assert "the controller holds ca.key" stays. It now passes on every node.
- Joins and removals work from any admin node's backend: a join command issued by admin2 names
  admin2 as peer and controller.

Acceptance tests
- [x] After a re-run, `ca.key` is byte-identical on every admin node.
- [x] With keepalived stopped on admin1, a join issued from admin2 (holding the external VIP)
      succeeds with admin2 as controller.
- [x] With admin1 powered off, a join is refused before anything changes: etcd 3.4 refuses
      `member add` while a member is down ("unhealthy cluster"). The dead node must be removed
      first (D3).

Done 2026-12-09 (`testenv/.state/scripts/d1btest.sh`, STAGE=down or join resumes). Leaf certs get
random serials, since several nodes now issue with the same CA. The join service checks
`etcdctl endpoint health --cluster` before the play and refuses with the down members' names. The
etcd health wait in the role checks only this node's member, so `install.sh` works while another
admin node is down. A joiner builds its initial cluster from `etcdctl member list`. Found and fixed
on the way: the learner task hid a failed `member add`, and the database role probes reset
passwords after any connection error (now only after a refused login, with retries).
Not done: a cluster whose nodes joined before D1b has the CA key only on the bootstrap node until
that node controls the next join.
- [x] Re-run `changed=0` on every node.

#### Task D2: Live admin node removal
- API with the refusals, service steps 1 to 8, UI button with a confirm dialog.

Acceptance tests
- [x] Remove admin4 from four: three voting etcd members, Patroni lists three, k3s lists three
      admin nodes, all reconcilers `ok`, re-run `changed=0` on the remaining nodes.
- [x] Remove the Patroni leader: `.1` moves within 10 seconds and the UI login keeps working.
- [x] Removing admin1 while it holds the external VIP: the op runs on another node, admin1 is
      removed, the remaining nodes converge.
- [x] The removed node joins again with a new token and passes `jointest.sh`.

Done 2026-12-09 (`testenv/.state/scripts/d2test.sh`, STAGE=leader or admin1 resumes). The node-side
steps are `installer/ansible/remove_admin.yml`. The switchover runs before keepalived stops, since
`.1` follows the Patroni leader. The internal VIP gap while removing the leader was 2 seconds.
Changes found by the tests:
- The removed node loses `/etc/k8s-appliance`, `/etc/patroni`, `/var/lib/k8s-appliance`,
  `/opt/k8s-appliance`, the appliance nginx configs and its data dirs. The nginx configs named the
  deleted TLS cert, so nginx failed on the rejoin. k3s goes with `k3s-uninstall.sh`. The internal
  address is released last, after the connection ends.
- The join service connection goes through `.1`, which moves during a removal. The service now
  checks its connection before each database block and reconnects for up to 60 seconds.
- Joins and removals refuse while another join or removal runs on any controller.
Open: a join that fails after etcd promotion leaves a member in etcd, Patroni and k3s with no
`admin_nodes` row. A retry of the join repairs it. A node given up halfway needs manual cleanup.

#### Task D3: Forced removal of a dead admin node
- The `force` path, the powered-off confirmation, the quorum check.

Acceptance tests
- [x] Power off admin3, force-remove it: the remaining nodes converge, re-run `changed=0`.
- [x] Force removal of a node that answers on SSH is refused.
- [x] After a disk wipe, admin3 joins again.
- [x] Power off admin1, force-remove it from the UI of the node that took the external VIP, then
      join a new node from there.

Done 2026-12-09 (`testenv/.state/scripts/d3test.sh`, STAGE=c, d or e resumes). The forced path is
`force_remove_admin` in the join service: refuse when the node answers on SSH or no etcd majority
is healthy, then `etcdctl member remove`, delete the k3s node and node password, then steps 7
and 8. The last test killed admin2, which held the external VIP and led Patroni: admin1 took the
external VIP at once, the internal VIP returned after 34 seconds (Patroni TTL 30 s), and admin1
ran the removal and the rejoin. The UI has a "Remove dead node" button that needs the typed text
"<host> is powered off".
Not tested: the no-majority refusal. With 2 members, one dead member stops etcd quorum, so Patroni
turns the database read-only and the request cannot even be stored.

#### Task D4: Cleanup of a failed join
A join that fails after the etcd promotion leaves the node in etcd and Patroni (and k3s, when it
got that far) with no `admin_nodes` row, so Remove cannot reach it. Added 2026-12-09 on request.
- `POST /api/admin-nodes/join/<id>/cleanup` for a `failed` join, with the same `force` and
  `confirm` rules as a removal. Migration 0007 adds the op kind `cleanup_join` (target: join id).
- The service uses the join row's hostname, address and host key. A node that answers on SSH goes
  through `remove_admin.yml` and steps 7 and 8. A node the operator confirmed powered off goes
  through the forced path.
- UI: "Clean up" and "Clean up (node is gone)" on failed join rows.

Acceptance tests
- [x] A join that fails at nginx after etcd and Patroni: the live cleanup removes the node from
      every member list, and the remaining nodes re-run with `changed=0`.
- [x] The same with the node powered off: the forced cleanup.
- [x] Refused: a join that is not `failed`, and a forced cleanup without the confirmation text.
- [x] The node joins cleanly afterwards.

Done 2026-12-09 (`testenv/.state/scripts/d4test.sh`). Not tested: a join that fails after the k3s
step. The cleanup deletes the k3s node and node password the same way a removal does.

## Out of scope

- Queued joins or ops whose controller died. They stay queued until that node returns.
- Wiping worker disks.
- Restoring quorum when most etcd members are dead (`--force-new-cluster`).
