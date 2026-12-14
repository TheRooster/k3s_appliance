# Research: load balancers for Services of type LoadBalancer (roadmap feature 5b)

Status 2026-12-13. Research and design only. No code changed. Web facts carry their URL. Repo facts name the
file that shows them.

## Decisions in short

1. A small Python controller watches Services and Nodes and writes `status.loadBalancer.ingress`. It does not
   implement the `LoadBalancer` interface of `k8s.io/cloud-provider`, because k3s needs no flag change for it.
2. It runs as `k8s-lb-controller` on every admin node, next to the reconcilers. It adds 0 packages on Debian 12,
   Ubuntu 24.04 and Rocky 9. A Postgres session advisory lock picks the one active writer.
3. It writes its own tables (`lb_services`, `lb_listeners`, `lb_hosts`) and 2 keys in `config_data`: `lb` in the
   haproxy row and `lb_tcp_ports` in each iptables row. A new trigger rule lets its role `lb_ctl` change only
   those 2 keys. The backend role stays limited to the nginx data of migration 0011.
4. Backends are the NodePorts of the ready workers of the app's pool. Addresses come from the Node objects.
5. A Service without `appliance.io/hostname` gets one VIP port per Service port. A Service with
   `appliance.io/hostname` gets a host route on 80 and 443. Ports 1024 to 29999 can be requested. Reserved ports
   are refused.
6. Uploaded certificates go to a table that the backend can write but not read back. Each admin node copies them
   to `/etc/haproxy/certs/lb/`, mode 0600.

## Repo facts checked

| Fact from the task | Result | Where |
|---|---|---|
| Admin nodes run the control plane with a NoSchedule taint | True | `installer/ansible/roles/k3s_server/templates/config.yaml.j2`, `node-taint` |
| Workers are diskless Alpine, PXE, DHCP | True. `configure_network("dhcp")`, k3s agent without `--node-ip` | `templates/bootstrap/alpine.j2`, `templates/bootstrap/alpine_ops.py` |
| haproxy and keepalived on the external VIP, port 8080 answers 503 | True | `templates/config/haproxy.j2`, `group_vars/all.yml` (`haproxy_port: 8080`) |
| servicelb is already off | True. `disable: [traefik, servicelb]` | `k3s_server/templates/config.yaml.j2` |
| One reconciler per app, render, validate, reload | True. haproxy is checked with `haproxy -c -f` before the file is replaced | `reconciler/daemon.py`, `reconciler/apps.py` (`Haproxy.validate`) |
| `external_vip_tcp_ports` opens ports on the VIP | True. Value `[8080, 8443]` | `installer/ansible/roles/iptables/tasks/main.yml` |
| Migration 0011 stops the backend from writing haproxy and iptables data | True. A trigger lets `appliance_admin` write only `app_name = 'nginx'` | `migrations/versions/0011_backend_config_data.py` |
| `admin_join` and `node_sync` have their own roles and grants | True. `common/tasks/db_role.yml` and `db_grants.yml`. `admin_join` may write all of `config_data` | `roles/admin_join/tasks/main.yml`, `roles/node_sync/tasks/main.yml` |
| The join service holds kubectl rights | True. It runs `k3s kubectl` as root with the admin kubeconfig | `reconciler/admin_join/k8s.py` |
| `node_sync` copies node status | True for Ready only. It stores no address | `reconciler/node_sync.py` |
| Other reconcilers use an advisory lock | False. The 4 reconcilers use none. The join service uses `pg_advisory_xact_lock` per claim and row leases (`lease_until`) | `reconciler/admin_join/queue.py`, migration 0010 |
| haproxy binds the VIP on a node that does not hold it | Works. `net.ipv4.ip_nonlocal_bind = 1` | `roles/postgres_patroni/tasks/main.yml` |

Worker addresses live in 2 places: Kea's `lease4` table (by MAC) and the `InternalIP` of the k3s Node object.
No appliance table copies them.

## 1. Interface

Decision: a small controller that lists and watches Services and Nodes over the API and patches
`services/status`. Reason: k3s already runs its own cloud controller without a service controller, so the small
controller needs no k3s flag, and a crash of it never blocks new workers.

What k3s does today, from its source:

1. With `--disable=servicelb`, k3s sets `DisableServiceLB` and starts its embedded cloud controller manager with
   `controllers=*,-route,-service`. No service controller runs. Source:
   https://github.com/k3s-io/k3s/blob/master/pkg/cli/server/server.go and
   https://github.com/k3s-io/k3s/blob/master/pkg/daemons/control/server.go (function `cloudControllerManager`).
2. The embedded provider returns `LoadBalancer()` with `LBEnabled` and `InstancesV2()` with `NodeEnabled`. It sets
   the provider ID `k3s://<node name>`. Source: https://github.com/k3s-io/k3s/blob/master/pkg/cloudprovider/cloudprovider.go
   and https://github.com/k3s-io/k3s/blob/master/pkg/cloudprovider/instances.go.
3. LoadBalancer Services with servicelb disabled "remain `pending` until another load balancer is installed", and
   their NodePorts are still allocated on every node. Source: https://docs.k3s.io/networking/networking-services.
4. The embedded controller clears the `node.cloudprovider.kubernetes.io/uninitialized` taint and sets node
   addresses from `--node-ip`. An external controller needs `--disable-cloud-controller` on all servers. With
   `--kubelet-arg=cloud-provider=external` and no working substitute, "nodes will remain tainted and
   unschedulable". Source: https://docs.k3s.io/networking/networking-services.
5. Config file keys are the flag names without `--`, and repeatable flags become YAML lists. Source:
   https://docs.k3s.io/installation/configuration.

Cost of the full cloud provider (option A):

1. Implement `GetLoadBalancer`, `GetLoadBalancerName`, `EnsureLoadBalancer`, `UpdateLoadBalancer` and
   `EnsureLoadBalancerDeleted`. Source: https://github.com/kubernetes/cloud-provider/blob/master/cloud.go.
2. The upstream service controller gives a finalizer (`service.kubernetes.io/load-balancer-cleanup`), retries,
   events and a node list filtered by Ready, the exclude label and the autoscaler taint. Source:
   https://github.com/kubernetes/cloud-provider/blob/master/controllers/service/controller.go.
3. It is a Go program. It needs a Go build, a binary per architecture (amd64 and arm64) and a rebuild for each k3s
   minor release, because `k8s.io/cloud-provider` follows the Kubernetes version.
4. Variant A1 replaces the k3s controller. Flags: `disable-cloud-controller: true` in
   `roles/k3s_server/templates/config.yaml.j2` on every server, and `kubelet-arg: [cloud-provider=external]` there
   plus `--kubelet-arg cloud-provider=external` in `join_k3s()` of `templates/bootstrap/alpine_ops.py`. The
   kubelet then adds the `node.cloudprovider.kubernetes.io/uninitialized` NoSchedule taint, which only the new
   controller removes. Source: https://kubernetes.io/docs/tasks/administer-cluster/running-cloud-controller/.
   The appliance must then also implement `InstancesV2`. A worker that PXE boots while the controller is down
   stays unschedulable.
5. Variant A2 keeps the k3s controller and runs a second cloud controller manager with only the `service`
   controller. No flag changes. The cost of 3 stays. The upstream node filter keeps admin nodes in the node list
   unless they carry `node.kubernetes.io/exclude-from-external-load-balancers`.

Cost of the small controller (option B):

1. About 400 lines of Python: list, watch, relist on HTTP 410, status patch, events. The watch API is a GET with
   `?watch`. Source: https://kubernetes.io/docs/reference/using-api/api-concepts/.
2. No finalizer. A full relist at start and every 60 seconds removes rows of Services that are gone. Reason: a
   finalizer blocks namespace deletion while the controller is down.
3. It handles Services with `spec.loadBalancerClass` unset or `appliance.io/haproxy`. The upstream service
   controller ignores Services with a class set. Source:
   https://kubernetes.io/docs/concepts/services-networking/service/ and `wantsLoadBalancer()` in
   https://github.com/kubernetes/cloud-provider/blob/master/controllers/service/controller.go.
4. Same pattern as kube-vip's cloud provider, which implements only the `loadBalancer` part and supports
   `spec.loadBalancerClass`. Source: https://github.com/kube-vip/kube-vip-cloud-provider. MetalLB also assigns
   addresses outside any cloud provider. Source: https://metallb.universe.tf/concepts/.

k3s server flags for option B: none new. `disable: [traefik, servicelb]` stays in
`roles/k3s_server/templates/config.yaml.j2`. One open item belongs here: kube-proxy serves NodePorts on all local
addresses in iptables mode by default (`--nodeport-addresses` defaults to `all`). Source:
https://kubernetes.io/docs/reference/command-line-tools-reference/kube-proxy/. The admin nodes run kube-proxy, so
NodePorts on the external address and the VIP may already be reachable, because kube-proxy DNATs in PREROUTING
before `APPL-INPUT`. Next: check it in `fwtest.sh`. If true, add `kube-proxy-arg: [nodeport-addresses=<internal_cidr>]`
to the same config file.

## 2. Language and where it runs

Decision: Python with the standard library, `psycopg2` and `jinja2`, as a systemd unit on every admin node.
Reason: it adds 0 packages and reuses `appliance_common.pipeline` and the token pattern of `node_sync`.

| Option | New packages on Debian 12, Ubuntu 24.04, Rocky 9 | Other cost |
|---|---|---|
| Python, `urllib` watch (like `node_sync.py`) | 0, 0, 0. `python3-psycopg2` and `python3-jinja2` come from the reconcilers role. `openssl` comes from the backend role | None |
| Python with the `kubernetes` client | 1 package plus its dependencies. Debian 12 has `python3-kubernetes` 22.6.0 with 11 dependencies (https://packages.debian.org/bookworm/python3-kubernetes). EPEL 9 has 26.1.0 (https://packages.fedoraproject.org/pkgs/python-kubernetes/python3-kubernetes/epel-9.html). Ubuntu 24.04 not checked, the package site timed out | Client version drifts from the k3s version |
| Go binary | 0 at run time | Go build, binaries for amd64 and arm64 with checksums (like `etcd_release_sha256` in `vars/RedHat.yml`), rebuild per k3s minor |
| Pod | 0 on the host | Needs an image source, a toleration of the control plane taint, Postgres credentials in a Secret, and host files for certificates and `systemctl reload haproxy`. The manifest rules refuse these settings for apps |

Process layout: one unit `k8s-lb-controller` per admin node, user `k8s-lbctl`, with a sudo rule for
`systemctl reload-or-restart haproxy` only (as `roles/reconcilers` writes for `k8s-reconciler`). Every instance
copies certificate files for its own node. Only the leader watches Services, writes tables and patches status.

Leader election: a session advisory lock, `pg_try_advisory_lock(<constant>)`, on a dedicated connection with TCP
keepalives in the DSN. The lock ends with the session, so a Patroni failover or a dead node frees it. A Lease
object (coordination.k8s.io) also works and is what control plane components use. Source:
https://kubernetes.io/docs/concepts/architecture/leases/. Reason for the lock: every write goes to Postgres anyway,
and the lock needs no extra RBAC. Two leaders for a few seconds do no harm, because each pass computes the same
data from the cluster and the unique keys of `lb_listeners` and `lb_hosts` stop double claims.

Kubernetes access: a service account `appliance-lb-controller` with a token Secret, as in
`roles/node_sync/tasks/main.yml`. ClusterRole: `services` get, list, watch. `services/status` patch. `nodes` get,
list, watch. `events` create. No kubectl and no admin kubeconfig.

## 3. Data flow

Decision: the controller writes its own tables plus 2 keys of `config_data`, through `update_config_data()` of
`appliance_common/pipeline.py`. Reason: `config_rendered.hash` is computed at write time from `config_data`
alone, so a reconciler that read other tables would break the hash check in `reconciler/daemon.py`.

Migration 0018:

| Table | Columns | Writer | Readers |
|---|---|---|---|
| `lb_services` | `namespace`, `name` (key), `uid`, `app`, `state` (`active`, `refused`), `message`, `updated_at` | `lb_ctl` | backend (UI) |
| `lb_listeners` | `port` (key), `namespace`, `name`, `service_port`, `node_port`, `check_port` | `lb_ctl` | backend |
| `lb_hosts` | `hostname` (key), `namespace`, `name`, `app`, `tls` (`none`, `terminate`, `passthrough`) | `lb_ctl` | backend |
| `lb_certs` | `name` (key), `cert_pem`, `key_pem`, `sans`, `not_after`, `sha256`, `uploaded_by`, `uploaded_at` | backend (INSERT, DELETE) | `lb_ctl` (all columns). Backend SELECT on every column except `key_pem` |

Trigger: migration 0018 replaces `config_data_guard()`. For `current_user = 'lb_ctl'` it allows only UPDATE of rows
with `app_name` `haproxy` or `iptables`. It requires `(NEW.data - 'lb') = (OLD.data - 'lb')` for haproxy and
`(NEW.data - 'lb_tcp_ports') = (OLD.data - 'lb_tcp_ports')` for iptables. For iptables it also refuses a port in
`lb_tcp_ports` that is outside 1024 to 29999 or that appears in `external_tcp_ports` or `external_vip_tcp_ports`.
The `appliance_admin` rule of 0011 stays as it is.

Grants for `lb_ctl` (new `db_role` and `db_grants` calls in a role `lb_controller`): `config_data` SELECT, UPDATE.
`config_templates` SELECT. `config_rendered` SELECT, INSERT, UPDATE, DELETE (the pipeline refreshes hashes).
`lb_*` tables SELECT, INSERT, UPDATE, DELETE. `apps`, `worker_nodes` (`label`, `pool`, `status`) and
`admin_nodes` SELECT.

Installer change: `reconciler/seed.py` and `reconciled_config.yml` replace the whole data row. They must keep the
`lb` and `lb_tcp_ports` keys of the existing row, or a reinstall drops every listener until the next controller
pass. A new admin node has no iptables row before its seed, so the controller pass also writes `lb_tcp_ports` into
every iptables row that lacks it.

Templates use `{% if lb is defined %}` because the pipeline renders with `StrictUndefined`.

Proposed addition to `templates/config/haproxy.j2`:

```
{% if lb is defined %}
{% for l in lb.listeners %}
frontend lb_{{ l.id }}
    mode tcp
    option tcplog
    bind {{ bind_address }}:{{ l.port }}
    timeout client 1h
    default_backend lb_{{ l.id }}

backend lb_{{ l.id }}
    mode tcp
    balance roundrobin
    timeout server 1h
{% if l.check_port %}
    option httpchk GET /healthz
    default-server check port {{ l.check_port }} inter 2s fall 2 rise 2
{% else %}
    default-server check inter 2s fall 2 rise 2
{% endif %}
{% for s in l.servers %}
    server {{ s.name }} {{ s.addr }}:{{ s.port }}{{ ' send-proxy-v2' if l.proxy_protocol else '' }}
{% endfor %}
{% endfor %}
{% endif %}
```

Proposed addition to `templates/config/iptables.j2`, after the `external_vip_tcp_ports` loop. The second rule lets
pods on workers reach the VIP. Today a packet from a worker to the VIP enters on the internal interface and every
VIP rule names the external one, so it is dropped.

```
{% if lb_tcp_ports is defined %}
# Load balancer ports of Services (k8s-lb-controller).
{% for port in lb_tcp_ports -%}
-A APPL-INPUT -i {{ external_iface }} -d {{ external_vip }} -p tcp --dport {{ port }} -j ACCEPT
-A APPL-INPUT -i {{ internal_iface }} -s {{ internal_cidr }} -d {{ external_vip }} -p tcp --dport {{ port }} -j ACCEPT
{% endfor -%}
{% endif %}
```

Example input. Pool `kube` has the ready workers `kube-1` (10.0.0.40) and `kube-2` (10.0.0.41). The VIP is
192.168.105.250.

1. Service `shop/web`, one port: `port: 9000`, `nodePort: 31000`, `externalTrafficPolicy: Cluster`.
2. Service `db/pg`, 2 ports: `port: 15432` with `nodePort: 31432`, and `port: 19187` with `nodePort: 31187`,
   `externalTrafficPolicy: Local`, `healthCheckNodePort: 32100`.

Data written by the controller:

```
haproxy, scope global, key lb:
{"listeners": [
  {"id": "db_pg_15432", "port": 15432, "check_port": 32100, "proxy_protocol": false,
   "servers": [{"name": "kube-1", "addr": "10.0.0.40", "port": 31432}, {"name": "kube-2", "addr": "10.0.0.41", "port": 31432}]},
  {"id": "db_pg_19187", "port": 19187, "check_port": 32100, "proxy_protocol": false,
   "servers": [{"name": "kube-1", "addr": "10.0.0.40", "port": 31187}, {"name": "kube-2", "addr": "10.0.0.41", "port": 31187}]},
  {"id": "shop_web_9000", "port": 9000, "check_port": null, "proxy_protocol": false,
   "servers": [{"name": "kube-1", "addr": "10.0.0.40", "port": 31000}, {"name": "kube-2", "addr": "10.0.0.41", "port": 31000}]}],
 "hosts": []}

iptables, every node scope, key lb_tcp_ports: [9000, 15432, 19187]
```

Listener ids join namespace, name and port with `_`. Namespaces and names are DNS labels without `_`, so 2 ids
never collide. Lists are sorted, so the same cluster state gives the same hash.

Rendered haproxy text for `shop/web` (one port):

```
frontend lb_shop_web_9000
    mode tcp
    option tcplog
    bind 192.168.105.250:9000
    timeout client 1h
    default_backend lb_shop_web_9000

backend lb_shop_web_9000
    mode tcp
    balance roundrobin
    timeout server 1h
    default-server check inter 2s fall 2 rise 2
    server kube-1 10.0.0.40:31000
    server kube-2 10.0.0.41:31000
```

Rendered haproxy text for `db/pg` (2 ports):

```
frontend lb_db_pg_15432
    mode tcp
    option tcplog
    bind 192.168.105.250:15432
    timeout client 1h
    default_backend lb_db_pg_15432

backend lb_db_pg_15432
    mode tcp
    balance roundrobin
    timeout server 1h
    option httpchk GET /healthz
    default-server check port 32100 inter 2s fall 2 rise 2
    server kube-1 10.0.0.40:31432
    server kube-2 10.0.0.41:31432

frontend lb_db_pg_19187
    mode tcp
    option tcplog
    bind 192.168.105.250:19187
    timeout client 1h
    default_backend lb_db_pg_19187

backend lb_db_pg_19187
    mode tcp
    balance roundrobin
    timeout server 1h
    option httpchk GET /healthz
    default-server check port 32100 inter 2s fall 2 rise 2
    server kube-1 10.0.0.40:31187
    server kube-2 10.0.0.41:31187
```

Rendered iptables lines (interface names `eth0` external and `eth1` internal as an example):

```
-A APPL-INPUT -i eth0 -d 192.168.105.250 -p tcp --dport 9000 -j ACCEPT
-A APPL-INPUT -i eth1 -s 10.0.0.0/24 -d 192.168.105.250 -p tcp --dport 9000 -j ACCEPT
-A APPL-INPUT -i eth0 -d 192.168.105.250 -p tcp --dport 15432 -j ACCEPT
-A APPL-INPUT -i eth1 -s 10.0.0.0/24 -d 192.168.105.250 -p tcp --dport 15432 -j ACCEPT
-A APPL-INPUT -i eth0 -d 192.168.105.250 -p tcp --dport 19187 -j ACCEPT
-A APPL-INPUT -i eth1 -s 10.0.0.0/24 -d 192.168.105.250 -p tcp --dport 19187 -j ACCEPT
```

Status patch on each Service (merge patch on `services/<name>/status`):

```
{"status": {"loadBalancer": {"ingress": [{"ip": "192.168.105.250", "ipMode": "Proxy",
  "ports": [{"port": 9000, "protocol": "TCP"}]}]}}}
```

`ipMode: Proxy` tells kube-proxy not to short cut traffic to the VIP inside the cluster. With the default `VIP`,
kube-proxy would send pod traffic for VIP:80 straight to one Service, which breaks host routes that share VIP:80.
Sources: https://kubernetes.io/docs/concepts/services-networking/service/ and
https://www.kubernetes.dev/resources/keps/1860/.

## 4. Backends

Decision: NodePorts of the workers that are Ready, not cordoned, and in the app's pool (all workers for an app
without a pool). Reason: the backend list changes only with the worker set, while pod endpoints change at each
rollout, and each change is a haproxy reload through the pipeline.

1. Pod endpoints would skip kube-proxy and keep the client address one hop longer, but need an EndpointSlice watch
   and reload haproxy on every pod restart. Rejected for the first version.
2. `externalTrafficPolicy: Cluster`: any worker forwards to any endpoint. kube-proxy SNATs, so the pod sees the
   worker address. Source: https://kubernetes.io/docs/tutorials/services/source-ip/. Check: TCP connect to the
   NodePort. kube-proxy rejects the connection when the Service has no endpoint, so the check fails on every worker.
3. `externalTrafficPolicy: Local`: only nodes with a local endpoint forward. Check: HTTP `/healthz` on
   `spec.healthCheckNodePort`, which answers 200 only on nodes with a local endpoint. Sources:
   https://kubernetes.io/docs/reference/networking/virtual-ips/ and https://kubernetes.io/docs/tutorials/services/source-ip/.
4. The kube-proxy port 10256 check is not usable as is. k3s starts kube-proxy with
   `healthz-bind-address=127.0.0.1`. Source: `kubeProxyArgs()` in
   https://github.com/k3s-io/k3s/blob/master/pkg/daemons/agent/agent_linux.go. The default elsewhere is
   `0.0.0.0:10256`. Source: https://kubernetes.io/docs/reference/command-line-tools-reference/kube-proxy/.
5. Source address: haproxy is a proxy, so the pod never sees the client address through kube-proxy. Host routes
   in HTTP mode add `X-Forwarded-For`. Dedicated ports and passthrough routes send PROXY protocol v2 only when the
   Service sets `appliance.io/proxy-protocol: "v2"`, because a backend that does not expect it breaks.
6. DHCP address changes: the controller reads `InternalIP` from `Node.status.addresses`. A worker gets its address
   at each PXE boot, and the k3s agent picks it at start, so a new address shows as a Node update. The controller
   rewrites the server list and haproxy reloads. Until then the health check marks the old address down.
7. Worker removal: `remove_worker` in `reconciler/admin_join/ops.py` runs cordon, drain, poweroff, then deletes the
   Node. The controller drops a node when it is cordoned (`spec.unschedulable`), so traffic leaves before the
   poweroff. The upstream controller does not filter cordoned nodes, so this is an appliance choice. A lost worker
   (`NotReady`) leaves the list at the next pass. A pool with no ready worker gives a backend with no servers, and
   haproxy closes new connections. The status stays, because the address is still right.
8. Admin nodes are never backends. Only workers carry the label `appliance/node-id`, and the control plane taint
   keeps pods off admin nodes.

## 5. Ports, host names and certificates

Decision: the Service port is the VIP port, and one annotation switches to host routing. Reason: an operator reads
the public port straight from the manifest, and `spec.loadBalancerIP` is deprecated since Kubernetes 1.24
(https://kubernetes.io/docs/concepts/services-networking/service/).

Annotations:

| Annotation | Values | Meaning |
|---|---|---|
| `appliance.io/hostname` | one lower case DNS name, at most 253 characters, no wildcard | Host route on 80 and 443 |
| `appliance.io/tls` | `none` (default), `terminate`, `passthrough` | How 443 works for the host |
| `appliance.io/proxy-protocol` | `v2` | Send PROXY protocol v2 to the backend on dedicated ports and passthrough |

Mapping:

1. No hostname: each TCP entry of `spec.ports` becomes a listener on VIP:`port`. UDP and SCTP ports are refused,
   because haproxy proxies TCP only.
2. Hostname: the port named `http`, or else port 80, is the HTTP backend. The port named `https`, or else port 443,
   is the passthrough backend. Other ports of the same Service become dedicated listeners as in 1.
3. `spec.loadBalancerIP` empty or equal to the external VIP is accepted. Any other value refuses the Service.
4. `tls: none`: VIP:80 routes by `Host`. Nothing on 443.
5. `tls: terminate`: haproxy ends TLS on 443 with the uploaded certificate whose SANs cover the host, and sends HTTP
   to the `http` port. VIP:80 answers with a redirect to https. A host without a matching certificate is refused,
   because haproxy would serve the default certificate.
6. `tls: passthrough`: VIP:443 picks the backend from the TLS server name with `req.ssl_sni` and passes the bytes.
   `req.ssl_sni` does not work on a `bind` with `ssl`, so passthrough and terminate share one TCP frontend.
   Source: haproxy 2.4 `configuration.txt`, https://github.com/haproxy/haproxy/blob/v2.4.0/doc/configuration.txt.

Shape of the host frontends:

```
frontend lb_https
    mode tcp
    bind 192.168.105.250:443
    tcp-request inspect-delay 5s
    tcp-request content accept if { req.ssl_hello_type 1 }
    use_backend lb_p_shop_api if { req.ssl_sni -i api.example.com }
    default_backend lb_tls_end

backend lb_tls_end
    mode tcp
    server local 127.0.0.1:10443 send-proxy-v2

frontend lb_https_end
    mode http
    bind 127.0.0.1:10443 accept-proxy ssl crt /etc/haproxy/certs/lb/
    option forwardfor
    use_backend lb_h_shop_web if { hdr(host),field(1,:),lower -m str shop.example.com }
    default_backend lb_no_host
```

A `crt` directory loads every file in it, and haproxy picks the certificate by SNI. Source: `crt` in
https://github.com/haproxy/haproxy/blob/v2.4.0/doc/configuration.txt. The installer writes a self signed default
certificate `00-default.pem`, so the directory is never empty and `haproxy -c` always passes. VIP:80 uses the same
`use_backend` rules in `mode http`, and an unknown host gets 503 as on port 8080.

haproxy versions: Debian 12 ships 2.6.12 (https://packages.debian.org/bookworm/haproxy). Rocky 9 ships 2.4.22 and
later 2.8.14 builds (https://vulners.com/rocky/RLSA-2025:21693). The template uses only 2.4 features. Ubuntu 24.04
not checked.

Port allocation: a port is accepted when it is in 1024 to 29999, not reserved and not held by another Service.

| Reserved | Why | Source |
|---|---|---|
| 22 (the probed sshd ports) | `external_tcp_ports` in the iptables data | `roles/iptables/tasks/main.yml` |
| 8080, 8443 | `external_vip_tcp_ports` (haproxy 503 frontend, admin UI) | `group_vars/all.yml` |
| 80, 443 | host routes | this design |
| 6443, 6444, 10250 | k3s API, its loopback API, kubelet. Bound on all addresses, so a VIP bind fails at reload | k3s defaults |
| 30000 to 32767 | NodePort range, DNATed by kube-proxy before haproxy | https://kubernetes.io/docs/reference/command-line-tools-reference/kube-proxy/ |

The controller reads the port lists from every iptables row of `config_data`, so a changed `admin_ui_port`,
`haproxy_port` or sshd port is reserved with no code change. 22, 6443 and 8443 are below 1024 or in the list, so
the task's list holds. 8080 is also reserved.

Conflicts: a port or host name that has a row keeps its owner. Among new claims, the Service with the older
`creationTimestamp` wins. The other Service gets an Event (`PortInUse` or `HostnameInUse`), state `refused` with the
message in `lb_services`, and an empty status. When the owner goes, the next pass gives the port to the waiting
Service.

Certificates: the backend uploads cert and key into `lb_certs`. The controller checks them with the `openssl` CLI
(key matches cert, SANs, expiry) before use. Each instance of the controller writes
`/etc/haproxy/certs/lb/<name>.pem` on its own node, directory 0700 and file 0600 owned by `k8s-lbctl`, then reloads
haproxy. The haproxy master runs as root and reads the files. Keys are then readable by `k8s-lbctl`, root, the
Postgres superuser and every Postgres backup. The backend role cannot read `key_pem` back.

## 6. Failure and security

1. Rejected config: `Haproxy.validate()` runs `haproxy -c -f` on the new file, and the daemon keeps the old file
   and writes `error` to `config_apply_status` on failure (`reconciler/daemon.py`). `haproxy -c` does not bind
   ports, so a bind conflict passes the check. Probably `systemctl reload` then succeeds while the haproxy master
   keeps the old workers (to verify on the VMs). Two limits follow: the controller refuses every bound port before
   it writes data, and the haproxy app gets a check after apply that each `lb` listener is in `ss -Hltn`.
2. Controller down: data stays, haproxy keeps serving, health checks drop dead workers. New Services stay pending.
3. Config text injection: annotation values reach the haproxy file. Host names must match
   `^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$` before they enter the data.
4. Who can request a port: every admin UI user who saves a manifest. All users are equal today
   (`specs/manifests-plan.md`). Nobody else creates Services, because only the join service applies manifests and
   pods get no rights by default.
5. App identity: `manifest_rules.render()` adds the label `appliance/app: <app>` to every Service and refuses a
   manifest that sets another value, as it does for `appliance/pool`. The controller ignores Services without the
   label or with an unknown app, with an Event. This ties each port and host name to an app.
6. Wrong pool: backends are the workers of the app's pool, so a Service cannot draw VIP traffic onto another
   pool's workers. A Service can still select pods of another app in the same namespace. Namespaces have no owner
   app today. That gap stays open in the first version.
7. Tenant limits: no reserved port, no host name owned by another app, at most 10 listeners and 20 host names per
   app, at most 200 listeners in total (config size and reload time). `appliance.io/tls: terminate` needs a
   certificate whose SANs cover the host.
8. Database limits: the 0018 trigger keeps `lb_ctl` to 2 keys. A bug in the controller cannot change
   `bind_port`, `external_vip_tcp_ports` or sshd rules.

## 7. Test plan on the QEMU cluster

New test `testenv/tests/lbtest.sh` on admin1, admin2 (Debian 12) and one Alpine worker, in the style of
`appstest.sh`. Each wait is bounded, and the test stops at the first FAIL.

1. Before the controller: a LoadBalancer Service shows `<pending>` and has a `nodePort`.
2. Port mode: an app with a Deployment and Service `web` on port 9000. Check status ingress ip `192.168.105.250`
   within 60 s, and `curl http://192.168.105.250:9000/` from the macOS host returns the page.
3. 2 ports: Service with ports 15432 and 19187. Check both answer, and `iptables -S APPL-INPUT` on admin1 and
   admin2 lists both ports.
4. Both admin nodes: `config_apply_status` is `ok` for haproxy and iptables on both, with the same haproxy hash.
5. Refusals: a Service on port 6443, then one on 9000 in a second app. Check empty status, the Event reason, state
   `refused` in `lb_services`, and an unchanged haproxy hash.
6. Hand over: delete the first `web`. Check the waiting Service gets 9000 within 60 s.
7. Host route: `appliance.io/hostname: shop.test`. Check `curl -H 'Host: shop.test' http://192.168.105.250/`
   returns the page and an unknown host gets 503.
8. TLS end: upload a self signed certificate for `shop.test`. Check `curl --resolve shop.test:443:192.168.105.250
   --cacert ...` returns the page, and port 80 redirects.
9. Leader change: stop the controller unit on the leader. Check a new Service gets its status from the other node
   within 60 s.
10. Worker gone: remove the worker with the existing operation. Check the haproxy backend has no server and the
    status stays. Boot it again and check the server comes back.
11. Delete: delete the app with objects. Check listeners, iptables lines and table rows are gone.

## 8. Phases

L0. Check the open items on the VMs: NodePort reachable on the VIP (step from section 1), reload result on a bind
    conflict (section 6, item 1). Check: 2 written answers in this file.
L1. `appliance_common/lb.py`: Service and Node objects to listeners, host routes, refusals and the `lb` data. The
    `appliance/app` label in `manifest_rules.render()`. Check: unit tests for the 2 examples of section 3, every
    refusal, and the rendered text passes `haproxy -c` where haproxy is installed.
L2. Migration 0018 (tables, trigger), role `lb_ctl` and grants, seed keeps the `lb` keys. Check: unit tests for the
    trigger, and a reinstall on the VMs keeps a hand written `lb` key.
L3. Templates `haproxy.j2` and `iptables.j2` with `lb is defined`. Check: with no `lb` key the rendered files are
    byte for byte the old ones on the VMs.
L4. `reconciler/lb_controller.py` with list, watch, advisory lock, data writes and status patch. Role
    `lb_controller` (user, service account, RBAC, token, unit). Port mode only. Check: steps 1 to 6 and 9 of the
    test plan.
L5. Host routes on 80, the internal VIP rule, listener check after apply. Check: step 7, and a pod on the worker
    reaches the VIP.
L6. Certificates: `lb_certs`, backend upload API, per node copy, default certificate, terminate and passthrough.
    Check: step 8, and the backend role gets a permission error on `SELECT key_pem`.
L7. Apps page: load balancers per app with state and message, certificate upload. Check: the UI shows a refused
    Service with its message.
L8. Steps 10 and 11, the full `lbtest.sh`, `docs/architecture.md` (service table, ports table) and roadmap status.
    Check: `lbtest.sh` passes from a fresh cluster.

## Address pool (decided 2026-12-13)

This replaces the single VIP in sections 3 and 5. The operator reserves a CIDR for the load balancers at install
time. Its addresses are held by keepalived on the active admin node, like the external VIP, and the operator keeps
other hosts out of the range.

1. A port is unique per address. A Service takes the address of the annotation `appliance.io/address` or of
   `spec.loadBalancerIP`, which must be in the pool. Without one it takes the first address where all its ports are
   free and keeps it. When no address fits, the Service is refused with `PortInUse`.
2. Host routes share ports 80 and 443 of the address of their Service. A host name is unique across all addresses,
   because DNS maps it to one address.
3. Data: each listener and host route carries `address`. `lb_tcp_ports` is a list of `{address, port}`. The table
   `lb_listeners` has the key (`address`, `port`). The `bind` line of haproxy uses the address of the listener.
4. The reserved ports apply to every address, because sshd and the k3s ports bind on all addresses.
5. Without `LB_POOL` the pool is the external VIP alone.
6. `appliance_common/lb.py` holds `validate_pool()` (at most 256 addresses) and the allocation. The installer
   and keepalived steps are L2b in `specs/workloads-lb-plan.md`.
7. A port is reserved only where the appliance binds it. Everywhere: the sshd ports (`external_tcp_ports`), 6443,
   6444 and 10250, which bind every address, and 80 and 443 for host routes. On the external VIP alone: 8080 and
   8443 (haproxy and the admin UI). Ports that bind an internal address (etcd 2379 and 2380, Postgres 5432, Patroni
   8008, nginx 80) are free on a pool address. This replaces the table of reserved ports in section 5.
8. The pool may not hold the external VIP and may not overlap the internal network or any admin node address.
   `validate_pool()` refuses it, and the installer calls it. Without `LB_POOL` the pool is the external VIP alone,
   and 8080 and 8443 are refused on it.

## L0 results (2026-12-13, Debian 12 test cluster)

1. NodePorts were open on the external address and on the VIP. A Service of type NodePort answered a TCP connect
   and a DNS query at `192.168.105.250:30531` and `192.168.105.11:30531` from the macOS host. kube-proxy DNATs in
   PREROUTING, so the `APPL-INPUT` rules never see the packet. haproxy only needs the NodePorts of workers, so
   the fix keeps every admin address out of the NodePort list. In
   `installer/ansible/roles/k3s_server/templates/config.yaml.j2`: `kube-proxy-arg: [nodeport-addresses=192.0.2.1/32]`,
   an address from the documentation range (RFC 5737) that no node holds. kube-proxy then writes 0 NodePort
   rules on the admin nodes. A TCP connect to the NodePort fails on every admin address (internal, external, VIP
   and 127.0.0.1) and works on the worker, `10.10.0.52:30531`, from both admin nodes. The first try, the internal
   CIDR, left the NodePorts open on `10.10.0.1`, `10.10.0.2` and `10.10.0.3`. A second installer run changes
   nothing. Workers keep the default (all addresses), and they hold only the internal address.

2. A bind conflict passes `haproxy -c` (exit 0) and the reload. With haproxy in master-worker mode, a second
   frontend on a port that another process holds does not stop `kill -USR2`. The master stays alive, 1 worker
   runs, the old frontend keeps answering, and haproxy does not listen on the clashing port. The reload reports
   success while the new config is not in effect. L4 and L5 must therefore read the listening ports after each
   apply and report a listener that is missing.
3. Pods on workers cannot reach the VIP. A busybox pod on `kube-6` got a closed connection to
   `192.168.105.250:8443` and `192.168.105.250:8080`, and to `192.168.105.11:22`. It reached the internal
   address `10.10.0.2:6443`. L5 adds an `APPL-INPUT` rule for the VIP ports on the internal interface.

The VMs have no `nc`. Use `timeout 4 bash -c '</dev/tcp/ADDR/PORT'` for a TCP check on them.

## Change of 2026-12-13: no host routes

Host routes (sections 5 and 7, steps 7 and 8, phase L6) are dropped. An ingress controller deployed as an app
serves host names and TLS, and it takes a Service of type LoadBalancer on ports 80 and 443 like any other. The
code lost `appliance.io/hostname`, `appliance.io/tls`, `lb_hosts` (migration 0019), the certificate rules and the
`hosts` part of the `lb` data. Ports 80 and 443 are open to a Service, because the appliance binds neither on an
external address. Explore later: expand the listener to read Gateway API `HTTPRoute` objects, so haproxy routes by
host name and path without an ingress controller.

## Summary

The appliance needs a small controller, not a cloud provider. k3s with `disable: [servicelb]` already starts its
embedded cloud controller with `controllers=*,-route,-service`. LoadBalancer Services stay pending, and no k3s flag
has to change. A full cloud provider would need Go builds per architecture and k3s minor release. In its
replacement form it also needs `disable-cloud-controller` and `cloud-provider=external`, and while it is down new
workers stay tainted.

`k8s-lb-controller` is Python with the standard library, `psycopg2` and `jinja2`. It adds 0 packages on the 3
distributions. It runs on every admin node. A Postgres session advisory lock picks the writer. Every instance copies
certificate files for its own node.

The controller writes `lb_services`, `lb_listeners` and `lb_hosts`. It changes only the `lb` key of the haproxy data
and the `lb_tcp_ports` key of each iptables row, through the existing pipeline. A trigger in migration 0018
enforces that. Migration 0011 stays intact for the backend.

Backends are NodePorts of ready, uncordoned workers in the app's pool. Addresses come from `Node.status.addresses`,
because `node_sync` stores none. Checks are a TCP connect for `Cluster` and `healthCheckNodePort` for `Local`. The
kube-proxy port 10256 is bound to 127.0.0.1 by k3s.

The Service port is the VIP port, in 1024 to 29999, minus reserved ports read from the iptables data, 80, 443,
6443, 6444, 10250 and the NodePort range. `appliance.io/hostname` with `appliance.io/tls` gives host routes on 80
and 443 with TLS end or passthrough. Status uses `ipMode: Proxy`.

Open items before coding: NodePorts may already be reachable on the VIP through kube-proxy. A bind conflict may
pass `haproxy -c` and a reload. Pods on workers cannot reach the VIP today. Phases L0 to L8 cover these items and
the work in about 9 days.
