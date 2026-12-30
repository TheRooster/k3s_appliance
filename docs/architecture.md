# Architecture

## Networks

```mermaid
flowchart LR
    users([Operator and users]) --- ext[External network]
    ext --- evip{{External VIP}}
    subgraph admins[Admin nodes]
        a1[admin1 .2]
        a2[admin2 .3]
        a3[admin3 .4]
    end
    evip --- admins
    admins --- ivip{{Internal VIP .1}}
    ivip --- int[Internal network]
    int --- w1[Worker]
    int --- w2[Worker]
```

keepalived moves both VIPs between admin nodes. The internal VIP follows the Postgres leader. The VRRP adverts of
both VIPs go over the internal network, from the admin address range only, so no host on the external network takes
part in the election. A node whose external link is down gives the external VIP up. Admin nodes route
and NAT traffic from the internal network to the external one. Nothing new from outside reaches the internal side.

## Services on an admin node

```mermaid
flowchart TB
    browser([Browser]) -->|8443| nginxE[nginx external]
    worker([Worker]) -->|DHCP 67| kea[Kea]
    worker -->|TFTP 69| tftp[tftp server]
    worker -->|HTTP 80| nginxI[nginx internal]
    nginxE --> backend[Flask backend 127.0.0.1:5000]
    nginxI --> backend
    backend --> pg[(Postgres + Patroni)]
    kea --> pg
    pg --> etcd[(etcd)]
    k3s[k3s server 6443] --> etcd
    join[k8s-admin-join] --> pg
    sync[k8s-node-sync] --> pg
    sync --> k3s
    join --> k3s
    rec[reconcilers] --> pg
    lbc[k8s-lb-controller] --> pg
    lbc --> k3s
    rec --> conf[haproxy, keepalived, iptables, nginx config]
```

| Service | Task |
|---|---|
| `k8s-admin-backend` | Dashboard (`/ui/`), apps page (`/ui/apps/`), pools page (`/ui/pools/`), nodes page (`/ui/nodes/`), API, worker discovery, boot scripts |
| `k8s-admin-join` | Adds and removes nodes, applies manifests, deploys apps in order and deletes them with `kubectl` |
| `k8s-node-sync` | Copies k3s node status into the database, marks lost workers. Reports every 30 seconds whether the services of its admin node run |
| `*-reconciler` | One per app: haproxy, keepalived, iptables, nginx. After a haproxy reload it reads the listening sockets and reports a bind that failed |
| `k8s-lb-controller` | Watches Services of type LoadBalancer. One node at a time holds the lock and writes listeners for haproxy and ports for iptables |
| haproxy | Answers 503 on port 8080 of the external VIP. It also listens on each load balancer address and port, with the NodePorts of the ready workers as servers |

## Ports

| Side | Ports | Open to |
|---|---|---|
| External VIP | TCP 8443, 8080 | Any |
| Load balancer pool addresses | TCP, one entry per published Service port | Any |
| External interface | sshd port | Any |
| Internal | UDP 67, 69, 8472. TCP 80, 6443 | Internal network |
| Internal | TCP 22, 2379, 2380, 5432, 8008, 10250 | Admin addresses (`.2` to `.32`) |

## Worker boot

```mermaid
sequenceDiagram
    participant W as Worker
    participant A as Admin node
    participant O as Operator
    W->>A: DHCP request
    A->>W: Address and iPXE binary (TFTP)
    W->>A: GET /ipxe/node
    A->>W: iPXE script, Alpine kernel and overlay
    alt First boot
        W->>A: Report hardware, then heartbeat
        W->>A: GET /inventory/ssh-keys (each heartbeat)
        O-->>W: SSH as root, prepare disks
        W->>A: Report the new disks
        O->>A: Save pre-config, press Reboot
        A->>W: Connect to the reboot port
    else Configured node
        W->>A: GET /bootstrap/TOKEN
        A->>W: Boot script
        W->>A: Join k3s, report active
    end
```

The backend checks each worker request against the DHCP lease of its MAC address. A boot token works once.

The boot script holds no cluster secret that lasts. Its k3s join token is a bootstrap token that the backend creates
for that boot, and k3s deletes it 15 minutes later. Its node password is random per worker and stored in
`worker_nodes`. Before it joins, the script drops every connection that a pod starts to the internal network, except
to the k3s API and the kubelet ports (chain `K8S-APPLIANCE-PODS` in the mangle table). A pod therefore cannot ask for
the boot script of its own node.

A configured worker keeps one address. When its pre-config is saved, the backend writes a Kea host reservation for
the address it leased in discovery, and every admin node's Kea reads that reservation from Postgres on each boot.
`k8s-node-sync` reserves the address of a configured worker that has none yet. The deprovision deletes the
reservation with the lease.

A worker in discovery runs `discover.sh`. It starts `sshd` while the nodes page holds at least one public key, and
installs the disk tools in the background. Every 30 seconds it rebuilds its facts (disks, partitions, LVM volumes,
RAID arrays, `sshd` state and host key fingerprint) and posts them again when they changed. A configured worker
starts its RAID arrays and volume groups, then mounts by UUID. Before it formats a device it reads the first
sectors, because busybox `blkid` shows no partition table and no LVM or RAID signature.

## Configuration pipeline

```mermaid
flowchart LR
    writer[Installer or backend] --> data[(config_data)]
    data --> hash[(config_rendered hash)]
    data -->|NOTIFY, and a periodic poll| rec[Reconciler on each node]
    rec --> render[Render template]
    render --> check{Validate}
    check -->|pass| apply[Replace file, reload]
    check -->|fail| keep[Keep old file]
    apply --> status[(config_apply_status)]
    keep --> status
```

The iptables reconciler restores the previous rules when the new rules cut off the database. Edits made by hand
to a managed file are overwritten.

## Data and secrets

| Data | Location |
|---|---|
| Inventory, users, DHCP leases, config | Postgres, replicated by Patroni |
| Cluster objects, Patroni state | etcd |
| Generated secrets | `/etc/k8s-appliance/secrets/` on each admin node |
| etcd CA and certificates | `/etc/etcd/pki/` on each admin node |
| Admin UI certificate and key, ACME settings and state | Postgres table `tls_settings`; served from `/etc/k8s-appliance/tls/admin-ui-active.*` |

Every admin node holds the etcd CA key. Root on one admin node gives control of the whole cluster.
