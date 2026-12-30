# Backup and restore

Every admin node backs itself up once a day. A backup holds 3 things:

| File | Content |
|---|---|
| `etcd.db` | A snapshot of the etcd member on the node. etcd holds the k3s cluster state and the Patroni leader key. |
| `postgres/<database>.dump` | `pg_dump -Fc` of each appliance database, read from the Patroni leader through the internal VIP. |
| `postgres/globals.sql.gz` | The Postgres roles and their password hashes (`pg_dumpall --globals-only`). |
| `config.tar.gz` | `/etc/k8s-appliance` with its secrets, `/etc/etcd/pki` with the etcd CA key, and the k3s tokens. |

Backups go to `/var/backups/k8s-appliance/<UTC time>/`. Only root can read them, because they hold every secret of
the cluster. The script checks each file before it renames the directory from `<time>.partial`, so a directory
without `.partial` is a whole backup. The newest 7 stay.

etcd and Postgres write to the same disk as the backups. A run starts only when the disk keeps the larger of 10% of
its size and 2 GiB free after a new backup, which the script takes to be the size of the newest one. When that is
short, the script deletes the oldest backups until it fits, and keeps at least 1. When 1 backup is left and it still
does not fit, the run fails at step `space` and writes nothing.

Copy backups off the admin nodes. A backup on a node is lost with the node's disk.

## Schedule and status

`k8s-appliance-backup.timer` runs `k8s-appliance-backup.service` at 02:30, plus up to 30 minutes of random delay.
A node that was off at that time runs the backup when it starts.

| Setting | install.sh config key | Default |
|---|---|---|
| Backups kept | `BACKUP_KEEP` | 7 |
| Time | `BACKUP_TIME`, a systemd `OnCalendar` value | `*-*-* 02:30:00` |

The admin node cards on the dashboard and the page of each admin node show a Backup light:

| Light | Meaning |
|---|---|
| green, with the age | The last backup is less than 26 hours old. |
| amber | The last backup is older than 26 hours. The timer did not run. |
| red, failed | The last run failed. The card names the step (`space`, `etcd`, `postgres` or `config`) and the error. |
| grey, none yet | The node has not run a backup since the install. |

To run a backup now, and to read its log:

```
sudo systemctl start k8s-appliance-backup
journalctl -u k8s-appliance-backup
cat /var/lib/k8s-appliance/backup-status.json
```

## Restore the appliance database

Use this after a bad change or a lost table, while etcd, Patroni and Postgres run. It replaces the whole `kea`
database: pools, workers, apps, images, users, audit log and Kea leases. Changes after the backup are lost.

1. On every admin node, stop the services that write to the database. The name of the Kea unit differs per
   distribution.

   ```
   sudo systemctl stop k8s-admin-backend k8s-node-sync k8s-lb-controller k8s-image-sync k8s-admin-join \
     haproxy-reconciler keepalived-reconciler nginx-reconciler iptables-reconciler
   sudo systemctl stop "$(systemctl list-unit-files --no-legend '*kea-dhcp4*' | cut -d' ' -f1 | head -1)"
   ```

2. On one admin node, restore the dump. The backup environment file holds the address and the password.

   ```
   sudo bash -c 'set -a; . /etc/k8s-appliance/backup.env;
     $PG_BIN/pg_restore --clean --if-exists --single-transaction -d kea /var/backups/k8s-appliance/TIME/postgres/kea.dump'
   ```

   `--single-transaction` makes the restore all or nothing. On an error the database stays as it was.

3. Start the services of step 1 again on every admin node.

## Restore etcd on a cluster with one admin node

Use this when etcd lost data, or a change to the k3s cluster must be undone. Changes to k3s objects after the
backup are lost. Patroni keeps its leader key in etcd and writes it again within seconds.

```
sudo bash -c '
  set -e; . /etc/default/etcd
  systemctl stop k3s etcd
  mv $ETCD_DATA_DIR $ETCD_DATA_DIR.before-restore
  if command -v etcdutl >/dev/null; then tool=etcdutl; else tool="env ETCDCTL_API=3 etcdctl"; fi
  $tool snapshot restore /var/backups/k8s-appliance/TIME/etcd.db --name $ETCD_NAME \
    --initial-cluster $ETCD_NAME=$ETCD_INITIAL_ADVERTISE_PEER_URLS \
    --initial-advertise-peer-urls $ETCD_INITIAL_ADVERTISE_PEER_URLS --data-dir $ETCD_DATA_DIR
  chown -R etcd:etcd $ETCD_DATA_DIR; restorecon -RF $(dirname $ETCD_DATA_DIR) 2>/dev/null || true
  systemctl start etcd k3s'
```

Delete `$ETCD_DATA_DIR.before-restore` when the cluster works again.

## Restore etcd on a cluster with more admin nodes

A snapshot restore starts a new etcd cluster with one member. The other members do not belong to it.

1. Choose the node to keep. Power off every other admin node.
2. On the kept node, run the steps of the section above.
3. Remove each other admin node with **Force remove** on the nodes page.
4. Join each removed node again from a clean disk, as the [install guide](install.md) describes.

This path is not tested in the VM suite. The single node restore and the forced removal and join are.

## Rebuild a lost admin node

A dead admin node of a cluster with others needs no backup: force-remove it, then join a new node. See
[operations](operations.md).

`config.tar.gz` matters when every admin node is lost. Install a new node with the same CIDR and external VIP, stop
its services, unpack `config.tar.gz` over `/`, restore etcd and the database as above, then run `install.sh` again.
This path is not tested.
