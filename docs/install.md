# Install guide

## Plan the network

| Item | Example | Rule |
|---|---|---|
| Internal network | `10.10.0.0/24` | Private IPv4, /26 or larger, on a segment with no other DHCP server |
| External VIP | `192.0.2.10` | A free address on the external subnet, different from every node address |
| Load balancer pool (optional) | `192.0.2.240/29` | A range on the external subnet that only the appliance uses, at most 256 addresses. It may not hold the VIP, a node address or the gateway |
| Internal VIP | `10.10.0.1` | Set by the installer: the first address |
| Admin nodes | `10.10.0.2` to `10.10.0.32` | The first node takes `.2` |
| Worker DHCP pool | from `10.10.0.33` | To the end of the network |

The internal network must be physically separate. Workers trust it during boot.

## First admin node

1. Install Debian 12, Ubuntu 24.04 or Rocky Linux 9 with 2 network interfaces.
2. Give the external interface an address and a default route.
3. Copy this repository to the node.
4. Run `sudo installer/install.sh`.

The installer asks for each missing value. On a terminal with `whiptail` installed (Debian and Ubuntu ship it,
Rocky needs `dnf install newt`) it shows screens for the mode (new cluster or join), the CIDR, the internal
interface, the external VIP, the admin user, the password and the HA posture. A review menu lists every value
and the optional ones (load balancer pool, Postgres data directory). Choose a line to change it. **Continue**
runs the full validation of the installer as a check run. A refused value shows the message and returns to the
menu, and nothing on the host changes until the check passes. Without `whiptail`, plain prompts ask for the
same values.

A node with an earlier install record resumes from it and asks only for what the record lacks. A run with
every value in flags or a config file shows no screens. `--non-interactive` never asks.

The installer finds the internal interface when only one other physical interface exists. Use
`--internal-iface` to choose, or pick it on the interface screen.

The join mode asks for the values of the join command from the admin UI (peer, address, SSH key, token). The
check contacts the peer with the token and removes what it added.

### Unattended install

Write the values to a file with mode 600:

```
CIDR=10.10.0.0/24
EXTERNAL_VIP=192.0.2.10
ADMIN_USER=admin
ADMIN_PASSWORD=change-this-password
HA_POSTURE=single
```

```
sudo installer/install.sh --config install.conf --non-interactive
```

`HA_POSTURE` is `single` or `ha3`. It records intent and does not change what is installed. Delete the file
after the install.

| Option | Effect |
|---|---|
| `--check` | Validates the inputs and changes nothing |
| `--check --diff` | Also shows what a run would change |
| `--pg-data-dir DIR` | Sets the Postgres data directory |
| `--lb-pool CIDR` | Reserves addresses for Services of type LoadBalancer (`LB_POOL` in a config file). Set it on the first node. Joins take it from the cluster |
| `--help` | Lists every option and config key |

A re-run after a failure finishes the install. A re-run on a finished node reports `changed=0`. A different
network, VIP or interface is refused. The log is `/var/log/k8s-appliance-install.log`.

## More admin nodes

Use 3 admin nodes for failure tolerance. A 2-node cluster stops when either node fails.

1. Install the same OS release as the first node, with 2 interfaces on the same 2 networks.
2. Set the hostname. It must be unique, lowercase letters, digits and dashes.
3. Check that `sshd` allows root login with a key (`PermitRootLogin prohibit-password`).
4. Copy this repository to the node.
5. On the nodes page of the UI, press **Add admin node** and copy the command.
6. Run the command as root on the new node, from the repository directory.
7. On the new card under **Admin nodes**, compare the SSH fingerprint with the one the node printed.
8. Press **Confirm**.

The existing cluster then configures the new node over SSH. The command waits and prints the progress. The
command expires at the time the UI shows. Join one node at a time.

## Workers

1. Connect the worker to the internal network.
2. Set the firmware to boot from the network first. Turn Secure Boot off.
3. Power it on. It boots Alpine and appears in the nodes page (`/ui/nodes/`) under **Waiting nodes**, named by its MAC address.
4. Press **Set up**. Choose the pool. The form preselects the one pool whose match rules fit the hardware,
   `kube` when none fits, and nothing when several fit. Type a hostname, or leave the field empty for the next
   name of the pool (`kube-1`, `rack-1`). The pool suggests mounts from the sizes and disk types it expects.
   Change any suggestion, then **Save pre-config**. To configure several waiting nodes at once, tick them and
   press **Assign pool**.
5. Press **Reboot**. The worker boots again and joins k3s.
6. Wait for the state `Ready`. The k3s node carries the hostname.

A hostname is one lowercase DNS label and is unique among all workers and admin nodes. It cannot change after the
worker joined: deprovision the worker and boot it again. Pool numbers only grow, so a removed name is not reused.
Workers set up before hostnames existed keep the name `node-` and the first 8 characters of their ID.

A mount names its device by filesystem UUID, partition GUID, LVM volume name, RAID array UUID, or by serial or WWN
when a disk has no filesystem yet. A device with none of these cannot be mounted. `/etc/fstab` on the worker lists
`UUID=` entries only. To make partitions, volumes or arrays first, store an SSH key and log in to the waiting
worker (see `docs/operations.md`, "Prepare the disks of a waiting worker").

A device with no filesystem, no partition table and no LVM or RAID signature gets a new filesystem (`ext4` or
`xfs`). The boot script does not format a device that already holds data. A worker keeps no OS on disk, so every boot repeats the network boot.

A discovered node with no pre-config is deleted after 24 hours without contact and without a DHCP lease.
