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

## Apps and manifests

An app holds the Kubernetes YAML of one deployment as manifests in a set order, for example a namespace, a
volume claim, a deployment and a service. Manage apps in `/ui/admin/` under **Apps**. The pool of an app is set
when the app is created, and the appliance adds `nodeSelector: appliance/pool: <pool>` to every pod template of
the app. An app with no pool applies to the whole cluster.

- **Save a manifest.** The join service runs a server side dry run, then `kubectl apply`. The state is `applied` or
  `invalid` with the message of `kubectl`. An invalid save keeps the last applied text.
- **Deploy.** The join service applies every manifest in order. After each one it waits up to 300 seconds for the
  deployments, stateful sets and daemon sets to roll out, and for claims of a storage class that binds at once.
  The first failure stops the run, marks the app `failed` and names the manifest. Manifests after it are not applied.
- **Order.** The Up and Down buttons change the step of a manifest. A step change applies nothing.
- **Delete.** Without the checkbox, the rows go and the objects stay in the cluster. With it, the join service
  runs `kubectl delete` for the manifests in reverse order, so the deployment goes before its claim and the
  namespace goes last. A failed delete keeps the rows, and the same delete can run again.

The appliance applies a manifest only when it is saved or deployed. A change made in the cluster by hand stays
until the next save or deploy. An object that an edit removes from the YAML stays in the cluster. Privileged pods,
host networking, `hostPort`, `hostPath` volumes, added capabilities other than `NET_BIND_SERVICE`, YAML anchors
and `List` objects are refused. A manifest holds at most 50 objects and 256 KiB.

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
| Manifest apply, app deploy and delete | `journalctl -u k8s-admin-join` (the **Operations** table of the admin page shows the result) |
| Worker boot | The worker console, lines that start with `k8s-appliance` |

## Not covered

- Backups of Postgres and etcd are not automated.
- A new etcd CA has no procedure. See [certificate rotation](../specs/etcd-cert-rotation.md).
