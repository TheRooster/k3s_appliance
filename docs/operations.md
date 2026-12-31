# Operations

## Check health

On an admin node:

```
sudo k3s kubectl get nodes
sudo patronictl -c /etc/patroni/config.yml list
sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt \
  --key /etc/etcd/pki/server.key --endpoints https://NODE_INTERNAL_IP:2379 endpoint health --cluster
```

The Admin page lists every change made through the UI or the API under Activity: who made it, when, and what it
changed. Daily backups and their restore are in [backup and restore](backup-restore.md).

The Disk light of an admin node shows the fullest of its local filesystems. It turns amber at 80% used and red
at 90%, and its tooltip lists each filesystem with its free space. etcd and Postgres stop writing on a full disk,
and the backup script refuses to run when a backup would leave less than 10% free.

## Users

The install creates the first admin UI user from `ADMIN_USER` and `ADMIN_PASSWORD`, with the role admin. A user
holds 1 or more roles, and a role holds permissions. A permission is an action on an object, with a scope:

- **Actions.** read, write and delete. Write covers creating and changing, including deploy, reboot and assign.
- **Objects.** Node, AdminNode, Pool, Image, Namespace, App, SSHKey, User, Role, Audit, Status, LoadBalancer and
  Certificate.
  App.<Kind> covers the manifests that hold objects of one kind, such as App.Secret or App.ClusterRoleBinding, and
  App.Other covers every kind not listed.
- **Scope.** All objects, or the named pools or namespaces. A Pool takes its own name. A Node takes the name of its
  pool, and a node without a pool is seen by any Node read. Namespace, App and App.<Kind> take the namespace.

The API refuses a request without the permission with 403, and the UI hides its page, panel or button. A list
shows only the objects in scope. The appliance comes with 4 roles:

| Role | Permissions |
|---|---|
| admin | every action on every object. Cannot be changed or deleted |
| apps | read everything. write and delete on App, Namespace and the namespaced App kinds. No ClusterRole, ClusterRoleBinding, PersistentVolume or Other |
| workers | read everything but App.Secret. write and delete on Node, Pool and Image |
| viewer | read everything but App.Secret |

Under **Roles** on the Admin page, a user with Role write makes a role from a grid: one row per object, a box per
action, and a scope field that takes pool or namespace names split by commas. A user gives, takes away or deletes
only roles whose permissions they hold, as wide as they hold them. So a user cannot give anyone more than they
have. Under **Users**, a user with User write adds a user with roles, sets the roles of a user, and deletes
another user. A password needs 8 to 1024 characters. Nobody deletes their own account or takes the admin role from
themselves, so 1 admin always stays. Every user can change their own password.

A workers user can still reach full control through a worker image (finding 3 of
`specs/security-review-2026-12-29.md`). An apps user can not bind a ClusterRole or make cluster wide objects, and
every object of an app goes in the namespace of the app (finding 1). Give App.ClusterRoleBinding, App.Other and
Image write only to people you would trust with admin.

A change of roles or of a role applies at the user's next request, and a deleted user is signed out then. A password change signs the user out of every other session.
A wrong current password counts as a failed login: 20 in 15 minutes from one address block the user from that
address until the count drops.

When the last admin password is lost, set a new one on an admin node. The command also gives that user the admin role. The command asks for the password, so it stays
out of the shell history and the process list:

```
sudo bash -c 'read -rsp "New password: " ADMIN_PASSWORD; echo; export ADMIN_PASSWORD
  . /etc/k8s-appliance/backend.env; cd /opt/k8s-appliance/backend
  ADMIN_DSN="$ADMIN_DSN" PYTHONPATH=/opt/k8s-appliance/lib python3 -m app.create_user admin'
```

## Admin UI certificate

The installer makes a self-signed certificate, and browsers warn about it. The certificate panel on the Admin page
replaces it, for users with the permission Certificate write:

- **Upload.** A PEM certificate, its chain after it, and a key that is not encrypted. The backend refuses a key of
  another certificate and a certificate that has ended.
- **ACME.** The appliance gets a certificate with a DNS-01 challenge and renews it. No port is opened: the CA checks
  a TXT record that lego writes through the API of your DNS provider. Give the domains, the provider by its lego
  name (see the [provider list](https://go-acme.github.io/lego/dns/)) and its credentials as `NAME=value` lines.
  Let's Encrypt is the default. A private ACME server takes its directory URL and, when its root is not public, its
  CA root as PEM.
- **Use the self-signed certificate.** Serves the installer's certificate again. The stored certificate and ACME
  settings stay.

Each admin node runs `k8s-tls-sync`, which installs the chosen certificate within 30 seconds. It tests the nginx
config before the reload and keeps the old certificate when the test fails.

`k8s-acme-renew.timer` starts a run every 5 minutes on each admin node. One node at a time runs lego, under a
database lock. A run calls the CA when a save or Renew now asks for a certificate, or when the last run is over 12
hours old. lego renews when about a third of the certificate's life is left. The panel shows the result of the last
run, and a failed run keeps the served certificate. lego runs as `k8s-acme`, an account that may only read the ACME
settings and write the result. Its state, the ACME account key included, is stored in the database, so every
admin node renews with the same account.

The backend stores the DNS credentials and does not read them back: the panel shows their names only. Save the
settings with the credentials empty to keep the stored ones. The backend refuses names that change how lego runs
(`LD_*`, `LEGO_*`, `PATH` and others), names that end in `_FILE`, which lego would read from a file on the node, and
the providers `exec` and `manual`.

The installer fetches lego v5.10.3 from GitHub and checks its SHA-256 (`installer/ansible/roles/tls/vars/main.yml`).

## Node pools

A pool holds match rules (architecture, CPU cores, memory, disks, MAC prefix, MAC vendor, hardware model,
discrete GPU, GPU make or model), Kubernetes labels and a mount template. Define pools in `/ui/pools/` under
**Pools**. The pool `kube` always exists and cannot be deleted. A pool with nodes cannot be deleted either.

Every worker carries the labels of its pool plus `appliance/node-id` and
`node-restriction.kubernetes.io/appliance-pool`. A kubelet may not set a label under `node-restriction.kubernetes.io`.
k8s-node-sync sets the pool key, within 30 s, on the k3s node whose name is the name the worker booted with. It
removes the key from every other node, so a node that joined with a stolen token gets no pool. The keys
`kubernetes.io`, `k8s.io`, `k3s.io` and `appliance/` are reserved. A label change on a pool, or a move of a
worker to another pool, queues a **Relabel** operation. The join service runs `kubectl label` on the running node,
and the **Operations** table shows the result. A node that is not running gets its labels at the next boot.

Each pool boots one image version. [Worker images](worker-images.md) covers upload, assign, roll back and delete.

## Apps and manifests

An app holds the Kubernetes YAML of one deployment as manifests in a set order, for example a volume claim, a
deployment and a service. Manage apps on the apps page, `/ui/apps/`. The namespace and the pool of an app are set
when the app is created. The appliance adds `nodeSelector: node-restriction.kubernetes.io/appliance-pool: <pool>`
to every pod template of the
app, and an app with no pool applies to the whole cluster.

- **Namespaces.** The Namespaces panel of the apps page adds and deletes namespaces. `default` is built in. Names
  that start with `kube-` are refused. Several apps can share a namespace. The appliance creates the namespace in
  the cluster before it applies a manifest of an app in it, and puts every namespaced object of the app there. A
  manifest of kind Namespace, or an object that names another namespace, is refused. Deleting an app keeps its
  namespace. A namespace that no app uses can be deleted, and the join service then deletes it in the cluster with
  everything left in it.
  The upgrade to this build turns each Namespace manifest into a namespace and gives each app the namespace of its
  objects, or `default`. An app whose objects were in several namespaces gets a message on the apps page.
- **Add an app.** The form takes the name, the namespace, the pool and any number of manifests. **Create and
  deploy** stores them together and applies them in order. If one is refused, nothing is stored.
- **Type.** Each manifest has a type, such as `Deployment`, `Service` or `PersistentVolumeClaim`. Choosing a type fills
  in a template. The YAML must hold at least one object of that kind. `Other` takes any YAML.
- **Expand.** Click the name of an app to see its manifests, one line each.

- **Save a manifest.** The join service runs a server side dry run, then `kubectl apply`. The state is `applied` or
  `invalid` with the message of `kubectl`. An invalid save keeps the last applied text.
- **Deploy.** The join service applies every manifest in order. After each one it waits up to 300 seconds for the
  deployments, stateful sets and daemon sets to roll out, and for claims of a storage class that binds at once.
  The first failure stops the run, marks the app `failed` and names the manifest. Manifests after it are not applied: they keep
  their state, which is `saved` for one that was never applied.
- **Order.** The Up and Down buttons change the step of a manifest. A step change applies nothing.
- **Delete.** Without the checkbox, the rows go and the objects stay in the cluster. With it, the join service
  runs `kubectl delete` for the manifests in reverse order, so the deployment goes before its claim. The namespace
  stays. A failed delete keeps the rows, and the same delete can run again.

The appliance applies a manifest only when it is saved or deployed. A change made in the cluster by hand stays
until the next save or deploy. An object that an edit removes from the YAML stays in the cluster. Privileged pods,
host networking, `hostPort`, `hostPath` volumes, added capabilities other than `NET_BIND_SERVICE`, `nodeName`,
Service `externalIPs`, a toleration of the admin node taint (`node-role.kubernetes.io/control-plane`, or every
taint), YAML anchors and `List` objects are refused, in pool apps and cluster apps alike. So are `HelmChart` and
`HelmChartConfig`, because k3s installs a chart as cluster-admin and past these checks. The k3s helm controller is
off for the same reason. To run a chart, render it with `helm template` and add the objects as manifests. The
cluster also refuses Service `externalIPs` made with kubectl (admission policy `appliance-no-external-ips`). A
manifest holds at most 50 objects and 256 KiB.

Manifests apply as the account `kube-system/appliance-app-applier`, never as cluster-admin. Kubernetes refuses a
Role, ClusterRole or binding that grants more than this account holds, so an app cannot bind cluster-admin. The
account holds:

- every right inside the namespace of each app;
- read on the built-in kinds in every namespace, except Secrets;
- write on CustomResourceDefinitions, ClusterRoles, ClusterRoleBindings, StorageClasses, PriorityClasses and
  IngressClasses;
- every right on the custom resources of each CRD that an app installs. A CRD in a group that the cluster already
  serves, or in a `cattle.io` group, is refused.

An operator whose ClusterRole needs more, such as Secret write or pod create in other namespaces, fails at the
deploy with a `forbidden` message. Run such an operator in its own namespace with a Role. Admission webhooks,
admission policies, APIService, RuntimeClass and CSIDriver objects are refused, as are role names that start with
`appliance-` or `system:` and an `aggregationRule`.

A manifest may hold PersistentVolumes, for example NFS, iSCSI or CSI volumes, but not `hostPath` or `local` ones.
The join service applies them as cluster-admin, and the account above holds no right to write them, so no app
account can make a volume at runtime.

Every app namespace enforces Pod Security `baseline`, and the admission policy `appliance-app-pods` refuses admin
node tolerations and `nodeName` there. Both check pods that operators and controllers make at runtime, too. An
existing namespace gets the labels at the next save, deploy or delete of one of its apps.

## Load balancers

A Service of type `LoadBalancer` gets an address of the pool and is published by haproxy on the admin nodes. The
pool is the `LB_POOL` range that the operator gave to the installer (a CIDR, at most 256 addresses). Without
it, the pool is the external VIP alone. The pool addresses move with the VIP when keepalived fails over.

- **Address.** A Service takes the first pool address where all its ports are free and keeps it. The annotation
  `appliance.io/address` or `spec.loadBalancerIP` names one. A name outside the pool is refused.
- **Ports.** A port is unique per address. Ports 22, 6443, 6444 and 10250 are refused on every address, and 8080
  and 8443 on the external VIP. Ports 80 and 443 are open to a Service, so an ingress controller can take them.
  UDP and SCTP are refused. A refusal covers the whole Service.
- **Backends.** haproxy sends traffic to the NodePort of each ready, uncordoned worker in the pool of the app. The
  annotation `appliance.io/proxy-protocol: v2` adds the PROXY header. The admin nodes serve no NodePort themselves.
- **Status.** The dashboard lists the apps, each with the address and ports of its Services, or the reason and message
  of a refusal. The haproxy light of an admin node turns amber when its config is not in sync. The NodePorts are in the tooltip of the address.
- **Reasons.** `PortReserved`, `PortInUse` and the others appear as an Event on the Service and as the message on
  the dashboard. `ListenerMissing` means a node could not bind the port because another process holds it. The
  Service stays published on the other node, and the node applies the config again when the port is free.
- **Host names.** The appliance does not route by host name. Run an ingress controller, and give its Service the
  ports 80 and 443 of a pool address.

A Service is ignored until it carries the label `appliance/app`, which the apps page adds to every Service that it
applies. A Service applied by hand with `kubectl` stays pending.

## Prepare the disks of a waiting worker

A worker that waits for pre-config accepts SSH logins as `root`, so partitions, LVM volumes and RAID arrays can be
made by hand before the first configured boot.

1. Store a public key under **Worker SSH keys** in `/ui/admin/`. Use the `.pub` file of the key. A change reaches a
   waiting worker within 30 seconds. With no key stored, the worker runs no SSH server.
2. Find the worker in the **Waiting** tab of `/ui/nodes/`. Its card shows `ssh root@ADDRESS` and the host key fingerprint of
   this boot. Compare the fingerprint with the one `ssh` prints, because the key is new on every boot.
   The card reads `installing tools` for about a minute after boot, then `no key stored` or the command.
3. Log in from an admin node, which has the internal address. The worker has `parted`, `sfdisk`, `wipefs`,
   `e2fsprogs`, `xfsprogs`, `lvm2` and `mdadm`. A diskless guest has no udev: after `sfdisk` run `mdev -s` to
   create the partition nodes.
4. The worker reports its devices again within 30 seconds. **Set up** then lists disks, partitions, LVM
   volumes and RAID arrays with kind, size and filesystem. A disk with partitions, a physical volume and a RAID
   member are greyed out, because another device uses them. Mount the partition, volume or array instead.

A device is named by its filesystem UUID, its partition GUID, its volume name (`lv:vg-name`), its array UUID
(`md:`), or the serial or WWN of a disk. At every boot the worker starts its RAID arrays and volume groups before
it mounts. A device with a filesystem is never formatted. A device with no filesystem, no partition table, no
volume signature and no holder gets the filesystem chosen in pre-config. Pool rules count whole disks only.

A configured worker runs no SSH server. Its keys and tools are gone after the first configured boot.

## Remove a worker

On the nodes page, press **Deprovision** on the card of the worker. The node is drained and powered off, and its record is deleted. Its
disks keep their data. A node that boots again appears as a new node.

A worker that k3s reports as not `Ready` for 5 minutes gets the state `lost`.

## Remove an admin node

| Situation | Action |
|---|---|
| The node is running | Press **Remove** on the nodes page. Its services, secrets and cluster data are deleted. It can join again |
| The node is dead | Power it off, press **Remove dead node** and type the confirmation text |

The last admin node cannot be removed. A normal removal needs every etcd member healthy. A forced removal needs
a majority of healthy members. Wipe a force-removed node before it is used again.

## Recover a failed join

1. Read the message on the card of the node under **Admin nodes** and the log `/var/log/k8s-admin-join/join-N.log`.
2. Press **Clean up** when the new node still answers SSH.
3. Press **Clean up (node is gone)** when it does not. Power it off first.
4. Fix the cause, then press **Add admin node** for a new command.

## Upgrade the appliance

Do one admin node at a time. Check health between nodes.

The upgrade to the build that moves the external VRRP adverts to the internal network splits the election until
every admin node runs it: an upgraded node and an old one both hold the external VIP. Upgrade the admin nodes one
after the other without a pause.

The upgrade to the build with the protected pool label (2026-12-31) changes the pool selector of pool apps.
Deploy each pool app again after the upgrade. Until then its pods keep the old `appliance/pool` selector, and a
worker loses that label at its next boot. A manifest that names `appliance/pool` itself is refused at the next save.

A configured worker gets no boot script while k3s calls it Ready, unless a reboot of it is open. A worker that
went down without the Reboot button boots at most 40 s later, when k3s stops calling it Ready.

1. Copy the new repository to the node.
2. Run `sudo installer/install.sh --check --diff` and read the changes.
3. Run `sudo installer/install.sh --non-interactive`.

The Build light of each admin node shows the first 12 characters of the hash of the repository the node was
installed from. The last task of a whole install run records it, so a run that failed half way leaves the old build.
The light is amber while other admin nodes run another build, and green when every node runs the same one.

## Logs

| What | Where |
|---|---|
| Install and upgrade | `/var/log/k8s-appliance-install.log` |
| Join and removal playbooks | `/var/log/k8s-admin-join/` |
| Backend and UI | `journalctl -u k8s-admin-backend` |
| Join service | `journalctl -u k8s-admin-join` |
| Config changes | `journalctl -u haproxy-reconciler` (also `keepalived-`, `iptables-`, `nginx-`) |
| Worker status, admin node hardware | `journalctl -u k8s-node-sync` |
| Image copies between admin nodes | `journalctl -u k8s-image-sync` |
| Load balancers | `journalctl -u k8s-lb-controller` |
| Backups | `journalctl -u k8s-appliance-backup` |
| Admin UI certificate | `journalctl -u k8s-tls-sync` and `-u k8s-acme-renew` (the Admin page shows the last run) |
| Manifest apply, app deploy and delete | `journalctl -u k8s-admin-join` (the apps page shows the result) |
| Worker boot | The worker console, lines that start with `k8s-appliance` |

## Not covered

- A new etcd CA has no procedure. See [certificate rotation](../specs/etcd-cert-rotation.md).
