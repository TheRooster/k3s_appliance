# Rotate the etcd certificates

The CA and every certificate under `/etc/etcd/pki` are valid for 10 years from creation. Nothing
renews them automatically. Each admin node holds the CA key, so it can issue its own certificates.

## Check the dates

On each admin node:

    for f in /etc/etcd/pki/{ca,server,client-patroni,client-k3s}.crt; do
      echo "$f $(sudo openssl x509 -enddate -noout -in $f)"; done

## Renew the server and client certificates

Do one admin node at a time. Start the next one only when this reports every member healthy. etcd
listens on the internal address only, so give the node's own:

    sudo ETCDCTL_API=3 etcdctl --cacert /etc/etcd/pki/ca.crt --cert /etc/etcd/pki/server.crt \
      --key /etc/etcd/pki/server.key --endpoints https://NODE_INTERNAL_IP:2379 endpoint health --cluster

    cd /etc/etcd/pki
    sudo mkdir -m 0700 old
    sudo mv server.crt server.key client-patroni.crt client-patroni.key client-k3s.crt client-k3s.key old/
    sudo bash /opt/k8s-appliance/repo/installer/install.sh --non-interactive
    sudo systemctl restart etcd patroni k3s

The install run issues each missing certificate from the CA of the node. After the checks pass,
remove `old/`. In a one-node cluster the restart stops the API and the database for a short time.

## Renew the CA

This procedure does not cover a new CA. Every node must trust the old and the new CA at the same
time during that change. Plan it before the date that `ca.crt` shows.
