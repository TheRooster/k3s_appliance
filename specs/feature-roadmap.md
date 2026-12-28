# Feature roadmap

Draft of 2026-12-10. Sizes: S is up to 2 days, M is 3 to 5 days, L is over 1 week. They are estimates.

## Order

| # | Feature | Size | Needs |
|---|---|---|---|
| 1 | Documentation | S | nothing |
| 2 | UI split and hostnames | M | nothing |
| 3 | Node pools | L | 2 |
| 4 | Apps of manifests per node pool (done) | M | 3 |
| 5 | Workloads and load balancers | L | 2 |
| 6 | TUI installer (done) | S to M | nothing |
| 7 | SSH and disk tools on pre-config workers (done) | M | nothing |

Documentation comes first because it describes the current system. Each later feature updates it.

## 1. Documentation

- README: what the appliance is, hardware and network requirements, quick install.
- Install guide: first node, joining a second and third node, booting workers.
- Architecture diagrams (Mermaid): services on an admin node, the two networks, the worker boot sequence,
  and the config pipeline.
- Operations guide: remove a node, recover a failed join, rotate certificates, read the logs.

## 2. UI split and hostnames

Today one page (`ui.html`, `ui.js`) holds everything behind a login.

- `/ui/` becomes the dashboard: admin and worker health, pool counts, reconciler status, running operations.
- `/ui/admin/` holds every action: add and remove nodes, pre-config, pools, workloads.
- A status API returns read-only data. The existing `/api` login and origin check stays on every action.

Decided: the dashboard requires a login.

Every page, message and confirmation names a node by its hostname. Admin nodes show their hostname already.
Workers show a MAC address, and their removal operations show a node UUID.

- A worker gets a hostname on its first configuration boot. The operator can type one on the pre-config screen.
- Without a typed name, the node takes the next name of the default node pool `kube`: `kube-1`, `kube-2`.
  The number increases and is not reused.
- This feature creates the `kube` pool with its name counter only. Match rules and labels come in feature 3.
- Workers configured before this feature keep their `node-<ID>` names, because a rename needs a reboot.
- The name goes into `worker_nodes.label`, with a unique index. It must differ from every admin hostname.
- MAC address, IP address and node ID stay visible as details.
- Renaming a configured node needs a reboot and removal of the old k3s node object.

## 3. Node pools

Feature 2 creates the default pool `kube`. A pool has a name, match rules, Kubernetes labels, a pre-config template (OS and mounts) and a name counter.

Match rules use what discovery reports now: architecture, CPU cores, memory, disks, MAC address and MAC
vendor. The system model from DMI would separate hardware better, so `discover.sh` should report it.

- The operator assigns the pool on the first configuration boot of new hardware.
- The pre-config screen preselects the pool whose rules match, or `kube` when none matches. Any other pool
  can be chosen.
- The pool fills in the OS, mounts, labels and hostname. Later boots keep the assignment.
- Several waiting nodes can be selected and assigned in one action.
- k3s receives the pool labels at agent install, which runs on every boot of a diskless worker.
- A label change on a running node goes through the join service, which holds the `kubectl` rights.
- A pool's mount template matches disks by size and by solid state or rotational. The first unused disk that fits
  each entry is suggested, and the operator can change it. A mount names its disk by filesystem UUID, else by
  serial or WWN, and `/etc/fstab` holds only `UUID=` entries, because device names differ between boots.
- Match rules also cover the discrete GPU (present or absent) and the GPU make or model. Discovery reports
  every PCI display adapter with its ids, and the admin node names it from the PCI id database (`hwdata`).
  A display adapter on PCI bus 0 and the server management and virtual adapters count as not discrete.

Each pool names its nodes `<pool>-<number>`, as `kube` does. The operator can still type a name.

Decided: hardware is assigned to a pool during its first configuration boot. No node is provisioned
without an operator action.

## 4. Apps of manifests per node pool

Done 2026-12-13. Operator documentation is in `docs/operations.md`.

k3s applies the files in `/var/lib/rancher/k3s/server/manifests` on admin nodes to the whole cluster. It has
no per-pool directory. The appliance therefore adds a `nodeSelector` for the pool label to each pod template.
Objects without pods (Namespace, ConfigMap, RBAC) apply to the cluster.

- Manifests are stored in Postgres. The join service applies them with `kubectl apply`. The k3s manifest
  directory is not used, because k3s keeps an Addon record for each file.
- Removal of the objects needs an explicit delete operation.
- The UI validates a manifest with a server-side dry run. The join service runs it, and the manifest is applied
  only after it passes.

Decided: the appliance injects the pool `nodeSelector`. The delete dialog has a checkbox to also delete the
objects, off by default. Details are in `specs/manifests-plan.md`.

Decided 2026-12-13: manifests belong to an app, which holds several manifests in a set order. The pool belongs to
the app. Saving applies one manifest, and Deploy applies all in order with a wait after each. A manifest is applied
only on save or deploy, never again by itself.

## 5. Workloads and load balancers

Done 2026-12-13: 5a (apps page) and 5b (load balancer controller, address pool, listener check, dashboard and apps
views). The form that builds a Deployment from an image and the Gateway API exploration remain as later work.

Re-planned 2026-12-13. Feature 5 has 2 parts.

5a. Apps page. The apps panel moves from the admin page to its own page, `/ui/apps/`, behind the same login.
The apps logic of feature 4 stays (manifests in order, deploy, delete). A form that builds a Deployment and a
Service from an image, replicas, ports, environment, volumes and a node pool is an optional later addition. It
would write manifests into an app.

5b. Load balancers through a custom cloud controller manager (CCM). A controller on the admin nodes watches
Services of type `LoadBalancer`, and only those. For each port of a Service it builds a TCP listener in haproxy
on an address of the pool that the operator reserved, and writes the address to
`status.loadBalancer.ingress`. Ports 80 and 443 are open to a Service, so an ingress controller deployed as an
app serves host names and TLS. Ports 22, 6443 and the admin ports of the VIP are refused. Worker addresses come
from DHCP, so the backend list must follow them. The research on how to build the CCM is in
`specs/ccm-research.md`. The steps follow from it.

Changed 2026-12-13: no host routes in the load balancers and no certificates. An ingress does that work.

Explore later: expand the load balancer listener to handle Gateway API `HTTPRoute` objects, so haproxy routes by
host name and path without an ingress controller. It needs the Gateway API CRDs, a watch on `Gateway` and
`HTTPRoute`, and a decision on TLS termination (certificates and ACME come back in that design).

## Security constraint for 4 and 5

Anyone who can submit a manifest controls the cluster. A privileged pod that tolerates the control-plane
taint gets root on an admin node, which holds the etcd CA key. The design needs these limits:

- The backend only stores requests. The root service validates and applies them, as it does for node
  operations now. Migration 0011 stops the backend from writing haproxy and iptables data.
- Privileged pods, host paths, host networking and control-plane tolerations are refused by default.
- Each change is recorded with the user name.

## 6. TUI installer

Done 2026-12-14. `installer/tui.sh` holds the screens. The review menu runs `install.sh --check --non-interactive` with
the typed values, so the validation exists once. Tested with the real whiptail under a pseudo terminal
(`testenv/tests/tuitest.sh`) and with a stub whiptail (`tests/unit/test_tui.py`).

- `install.sh` shows `whiptail` screens when it runs on a terminal and inputs are missing.
- The screens cover mode (new cluster or join), interfaces, CIDR, external VIP, admin user and password.
- A summary screen shows every value before anything changes.
- `--non-interactive` and `--config` behave as now. Without `whiptail`, the current prompts remain.

## 7. SSH and disk tools on pre-config workers

A worker that waits for pre-config runs the discovery script only. The operator cannot log in to prepare its
hardware.

- The discovery boot installs and starts `sshd`.
- It installs partition and filesystem tools: `parted`, `sfdisk`, `lsblk`, `blkid`, `wipefs`, `e2fsprogs`,
  `xfsprogs`, `lvm2` and `mdadm`.
- Login is by SSH key only. The operator stores a public key in the admin UI. No password login exists.
- Without a stored key, `sshd` does not start.
- The UI shows the node address and the `ssh` command.
- The node reports its disks again after the operator changes them, so pre-config offers the current disks.
- Configured workers get no `sshd` from this feature.

Done 2026-12-13 (specs/preconfig-ssh-plan.md). Decided: pre-config accepts partitions and LVM volumes as well as whole disks.

- Discovery reports partitions, LVM volumes and RAID arrays with size, filesystem type and UUID.
- Every boot of a configured worker assembles RAID arrays and activates volume groups before mounting.
- A device that holds a filesystem is not formatted. This is the current rule for whole disks.
- An empty partition or volume gets the filesystem chosen in pre-config.
- `fstab` entries keep using the filesystem UUID.

## Possible later features

These are not planned. Each needs a plan of its own before work starts.

### VLAN trunks on admin nodes (M)

Noted 2026-12-28. An admin node with one physical NIC and a VLAN interface per network (for example `eth0.10`
external and `eth0.20` internal) does not install today.

- `internal_iface_for` in `installer/lib.sh` skips interfaces without `/sys/class/net/X/device`. A VLAN interface
  has none, so the install stops unless `--internal-iface` is given. The join command from the UI needs it too.
- The network role writes the internal interface as plain Ethernet. netplan needs a `vlans:` entry with `id` and
  `link`, and NetworkManager needs a `type=vlan` connection with its parent. Both fail today. ifupdown and
  systemd-networkd match by name and probably work, unless the OS already configures that VLAN.
- The change: read the VLAN id and parent from `ip -d link show`, accept a VLAN interface as a candidate, and write
  the VLAN form for each of the 4 network managers. Keep the OS's own VLAN definition when one exists.
- Test: `vde_switch` can tag ports, so 2 admin VMs on one trunk port each and a worker on an untagged port cover
  it. Run it on Debian (ifupdown) and Rocky 9 (NetworkManager).

Workers stay on untagged ports: an access port in the internal VLAN, or the native VLAN of a trunk. Tagged worker
ports are out of this feature, because PXE firmware, the appliance's iPXE binaries and the `ip=dhcp` kernel line
all use the untagged NIC.

Switch needs that hold with or without this feature: Kea is the only DHCP server on the internal VLAN, worker ports
start fast (STP edge or portfast), VRRP multicast to 224.0.0.18 passes between admin node ports, and no other VRRP
router on the external VLAN uses the same `virtual_router_id`.
