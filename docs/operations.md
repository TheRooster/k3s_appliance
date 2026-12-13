# Operations

## Check health

On an admin node:

```
sudo k3s kubectl get nodes
sudo patronictl -c /etc/patroni/config.yml list
sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt \
  --key /etc/etcd/pki/server.key --endpoints https://NODE_INTERNAL_IP:2379 endpoint health --cluster
```

## Node pools

A pool holds match rules (architecture, CPU cores, memory, disks, MAC prefix, MAC vendor, hardware model,
discrete GPU, GPU make or model), Kubernetes labels and a mount template. Define pools in `/ui/admin/` under
**Pools**. The pool `kube` always exists and cannot be deleted. A pool with nodes cannot be deleted either.

Every worker carries the labels of its pool plus `appliance/node-id` and `appliance/pool`. The keys
`kubernetes.io`, `k8s.io`, `k3s.io` and `appliance/` are reserved. A label change on a pool, or a move of a
worker to another pool, queues a **Relabel** operation. The join service runs `kubectl label` on the running node,
and the **Operations** table shows the result. A node that is not running gets its labels at the next boot.

## Remove a worker

On the admin page, press **Deprovision** in the worker row. The node is drained and powered off, and its record is deleted. Its
disks keep their data. A node that boots again appears as a new node.

A worker that k3s reports as not `Ready` for 5 minutes gets the state `lost`.

## Remove an admin node

| Situation | Action |
|---|---|
| The node is running | Press **Remove** on the admin page. Its services, secrets and cluster data are deleted. It can join again |
| The node is dead | Power it off, press **Remove dead node** and type the confirmation text |

The last admin node cannot be removed. A normal removal needs every etcd member healthy. A forced removal needs
a majority of healthy members. Wipe a force-removed node before it is used again.

## Recover a failed join

1. Read the message under **Join requests** and the log `/var/log/k8s-admin-join/join-N.log`.
2. Press **Clean up** when the new node still answers SSH.
3. Press **Clean up (node is gone)** when it does not. Power it off first.
4. Fix the cause, then press **Add admin node** for a new command.

## Upgrade the appliance

Do one admin node at a time. Check health between nodes.

1. Copy the new repository to the node.
2. Run `sudo installer/install.sh --check --diff` and read the changes.
3. Run `sudo installer/install.sh --non-interactive`.

## Logs

| What | Where |
|---|---|
| Install and upgrade | `/var/log/k8s-appliance-install.log` |
| Join and removal playbooks | `/var/log/k8s-admin-join/` |
| Backend and UI | `journalctl -u k8s-admin-backend` |
| Join service | `journalctl -u k8s-admin-join` |
| Config changes | `journalctl -u haproxy-reconciler` (also `keepalived-`, `iptables-`, `nginx-`) |
| Worker status | `journalctl -u k8s-node-sync` |
| Manifest apply and delete | `journalctl -u k8s-admin-join` (the **Operations** table of the admin page shows the result) |
| Worker boot | The worker console, lines that start with `k8s-appliance` |

## Not covered

- Backups of Postgres and etcd are not automated.
- A new etcd CA has no procedure. See [certificate rotation](../specs/etcd-cert-rotation.md).
