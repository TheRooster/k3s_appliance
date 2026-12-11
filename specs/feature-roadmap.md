# Feature roadmap

Draft of 2026-12-10. Sizes: S is up to 2 days, M is 3 to 5 days, L is over 1 week. They are estimates.

## Order

| # | Feature | Size | Needs |
|---|---|---|---|
| 1 | Documentation | S | nothing |
| 2 | UI split and hostnames | M | nothing |
| 3 | Node pools | L | 2 |
| 4 | Manifests per node pool | M | 3 |
| 5 | Workloads and load balancers | L | 2 |
| 6 | TUI installer | S to M | nothing |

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
- Mount rules name disks by property (size, type), because device names differ between machines.

Each pool names its nodes `<pool>-<number>`, as `kube` does. The operator can still type a name.

Decided: hardware is assigned to a pool during its first configuration boot. No node is provisioned
without an operator action.

## 4. Manifests per node pool

k3s applies the files in `/var/lib/rancher/k3s/server/manifests` on admin nodes to the whole cluster. It has
no per-pool directory. The appliance therefore adds a `nodeSelector` for the pool label to each pod template.
Objects without pods (Namespace, ConfigMap, RBAC) apply to the cluster.

- Manifests are stored in Postgres. A new reconciler writes them to every admin node.
- k3s keeps objects when their file is removed, so removal needs an explicit delete operation.
- The UI validates a manifest with a server-side dry run before saving it.

## 5. Workloads and load balancers

- The deploy page takes an image, replicas, ports, environment, volumes and a node pool. A second tab takes
  YAML.
- A load balancer is published on the external VIP in one of two ways, chosen per service:
  - Its own TCP port. This works for HTTP and other TCP protocols.
  - A host name on ports 80 and 443. haproxy picks the backend from the `Host` header or the TLS server name.
- A host name on 443 either ends TLS in haproxy, with an uploaded certificate, or passes TLS through to the pod.
- The backends of both kinds are a NodePort on the ready workers.
- `haproxy.j2` gains frontends and backends from `config_data`. It has one frontend with no backend now.
- The ports in use join `external_vip_tcp_ports` in the iptables data. Ports 22, 6443 and 8443 are refused for
  a service. A host name is unique across services.
- Uploaded private keys are stored where only the root service and haproxy read them.
- Worker addresses come from DHCP. The backend list must follow them, or Kea needs a reservation per node.

Decided: both ports and host names.

Decided: the first version takes uploaded certificates only. ACME comes in a later version.

## Security constraint for 4 and 5

Anyone who can submit a manifest controls the cluster. A privileged pod that tolerates the control-plane
taint gets root on an admin node, which holds the etcd CA key. The design needs these limits:

- The backend only stores requests. The root service validates and applies them, as it does for node
  operations now. Migration 0011 stops the backend from writing haproxy and iptables data.
- Privileged pods, host paths, host networking and control-plane tolerations are refused by default.
- Each change is recorded with the user name.

## 6. TUI installer

- `install.sh` shows `whiptail` screens when it runs on a terminal and inputs are missing.
- The screens cover mode (new cluster or join), interfaces, CIDR, external VIP, admin user and password.
- A summary screen shows every value before anything changes.
- `--non-interactive` and `--config` behave as now. Without `whiptail`, the current prompts remain.
