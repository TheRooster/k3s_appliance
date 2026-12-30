#!/usr/bin/env bash
# Backups (docs/backup-restore.md) on admin1 of a cluster with one admin node. The timer is armed, a run writes a
# backup that checks out, k8s-node-sync reports it, old backups go, a failed run leaves no directory, and a disk
# without room deletes all but 1 backup and writes nothing. Then the restore steps of the docs bring back a deleted
# Postgres row and a deleted k3s object.
# Stops at the first failure. Every wait has a limit.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
B=/var/backups/k8s-appliance
# Run the backup script with the unit's environment and extra VAR=VALUE words. Prints its exit status.
backup() { vm 1 "sudo bash -c 'set -a; . /etc/k8s-appliance/backup.env; $*; /usr/local/sbin/k8s-appliance-backup >/dev/null 2>&1; echo \$?'" | tail -1; }
st() { vm 1 'cat /var/lib/k8s-appliance/backup-status.json' | python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1"; }
count() { vm 1 "sudo find $B -mindepth 1 -maxdepth 1 -name '2*' -type d | wc -l" | tr -d ' '; }
k() { vm 1 "sudo k3s kubectl $*"; }
# The services that hold connections to the appliance database, as the docs list them.
CLIENTS="k8s-admin-backend k8s-node-sync k8s-lb-controller k8s-image-sync k8s-admin-join haproxy-reconciler \
keepalived-reconciler nginx-reconciler iptables-reconciler"
KEA='$(systemctl list-unit-files --no-legend "*kea-dhcp4*" | cut -d" " -f1 | head -1)'

echo "=== a run of the unit writes a backup"
check "timer enabled" "$(vm 1 'systemctl is-enabled k8s-appliance-backup.timer')" enabled
check "timer has a next run" "$(vm 1 'systemctl show -p NextElapseUSecRealtime --value k8s-appliance-backup.timer' | grep -c .)" 1
vm 1 'sudo systemctl start k8s-appliance-backup' || { echo "FAIL backup unit: $(vm 1 'sudo journalctl -u k8s-appliance-backup -n 5 --no-pager')"; exit 1; }
check "status ok" "$(st state)" ok
D=$(st dir)
check "files of the backup" "$(vm 1 "sudo ls $D $D/postgres" | grep -cE '^(etcd.db|config.tar.gz|globals.sql.gz|kea.dump)$')" 4
check "backup directory only root reads" "$(vm 1 "sudo stat -c %a $B $D")" "$(printf '700\n700')"
check "etcd snapshot readable" "$(vm 1 "sudo ETCDCTL_API=3 etcdctl snapshot status $D/etcd.db -w json 2>/dev/null || sudo etcdutl snapshot status $D/etcd.db -w json" | grep -c totalKey)" 1
check "secrets in the config archive" "$(vm 1 "sudo tar -tzf $D/config.tar.gz" | grep -c 'etc/k8s-appliance/secrets/patroni_superuser_password$')" 1
check "k3s token in the config archive" "$(vm 1 "sudo tar -tzf $D/config.tar.gz" | grep -c 'var/lib/rancher/k3s/server/token$')" 1
# The report names the new directory, so an ok report of an earlier run does not pass.
wait_until 120 "k8s-node-sync reports the backup" "[ \"\$(su_sql 1 \"select detail->>'dir' from admin_services where node_id = 'admin1' and service = 'backup'\")\" = $D ]"
check "report state" "$(su_sql 1 "select state from admin_services where node_id = 'admin1' and service = 'backup'")" ok

echo "=== only BACKUP_KEEP backups stay"
for n in 1 2 3; do sleep 1; check "run $n with BACKUP_KEEP=2" "$(backup BACKUP_KEEP=2)" 0; done
check "2 backups kept" "$(count)" 2

echo "=== a failed run leaves no directory"
check "run with Postgres out of reach fails" "$(backup PGHOST=127.0.0.2 PGCONNECT_TIMEOUT=3)" 1
check "status failed" "$(st state)" failed
check "failed step" "$(st step)" postgres
check "no partial directory" "$(vm 1 "sudo find $B -name '*.partial' | wc -l" | tr -d ' ')" 0
check "still 2 backups" "$(count)" 2
wait_until 120 "k8s-node-sync reports the failure" "[ \"\$(su_sql 1 \"select state from admin_services where node_id = 'admin1' and service = 'backup'\")\" = failed ]"

echo "=== a disk without room keeps 1 backup and writes nothing"
check "run with 2 backups" "$(backup BACKUP_KEEP=2)" 0
check "2 backups before" "$(count)" 2
check "run that needs 100 TiB free fails" "$(backup BACKUP_MIN_FREE_MB=104857600)" 1
check "status failed" "$(st state)" failed
check "failed step" "$(st step)" space
check "1 backup kept" "$(count)" 1
check "no partial directory" "$(vm 1 "sudo find $B -name '*.partial' | wc -l" | tr -d ' ')" 0

echo "=== restore a database"
su_sql 1 "insert into node_pools (name) values ('backuptest')" >/dev/null
k "create configmap backuptest -n default --from-literal=a=b" >/dev/null
check "backup with the marks" "$(backup true)" 0
D=$(st dir)
su_sql 1 "delete from node_pools where name = 'backuptest'" >/dev/null
check "pool deleted" "$(su_sql 1 "select count(*) from node_pools where name = 'backuptest'")" 0
vm 1 "sudo systemctl stop $CLIENTS $KEA"
check "pg_restore" "$(vm 1 "sudo bash -c 'set -a; . /etc/k8s-appliance/backup.env; \$PG_BIN/pg_restore --clean --if-exists --single-transaction -d kea $D/postgres/kea.dump && echo restored'" | tail -1)" restored
vm 1 "sudo systemctl start $CLIENTS $KEA"
check "pool back" "$(su_sql 1 "select count(*) from node_pools where name = 'backuptest'")" 1
# The backend starts listening a few seconds after systemctl start returns.
wait_until 60 "login after the restore" "[ \"\$(login)\" = 200 ]"

echo "=== restore etcd on a cluster with one admin node"
k "delete configmap backuptest -n default" >/dev/null
check "configmap deleted" "$(k 'get configmap backuptest -n default --ignore-not-found' | grep -c backuptest)" 0
vm 1 "sudo bash -c '
  set -e; . /etc/default/etcd
  systemctl stop k3s etcd
  rm -rf \$ETCD_DATA_DIR.before-restore; mv \$ETCD_DATA_DIR \$ETCD_DATA_DIR.before-restore
  if command -v etcdutl >/dev/null; then tool=etcdutl; else tool=\"env ETCDCTL_API=3 etcdctl\"; fi
  \$tool snapshot restore $D/etcd.db --name \$ETCD_NAME --initial-cluster \$ETCD_NAME=\$ETCD_INITIAL_ADVERTISE_PEER_URLS \
    --initial-advertise-peer-urls \$ETCD_INITIAL_ADVERTISE_PEER_URLS --data-dir \$ETCD_DATA_DIR >/dev/null
  chown -R etcd:etcd \$ETCD_DATA_DIR; restorecon -RF \$(dirname \$ETCD_DATA_DIR) 2>/dev/null || true
  systemctl start etcd k3s'" || { echo "FAIL etcd restore"; exit 1; }
wait_until 300 "admin1 Ready after the restore" "vm 1 'sudo k3s kubectl get node admin1 --no-headers' | grep -qw Ready"
check "configmap back" "$(k 'get configmap backuptest -n default -o jsonpath={.data.a}')" b
wait_until 120 "Postgres answers after the restore" "[ \"\$(su_sql 1 'select 1')\" = 1 ]"
wait_until 60 "login after the etcd restore" "[ \"\$(login)\" = 200 ]"
k "delete configmap backuptest -n default" >/dev/null
su_sql 1 "delete from node_pools where name = 'backuptest'" >/dev/null
vm 1 "sudo rm -rf /var/lib/etcd/default.before-restore"
rerun_nodes 1
echo DONE
