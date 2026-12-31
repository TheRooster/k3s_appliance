# Security review, 2026-12-29

The attacker starts outside the appliance, with network access to the external interface only. The internal network
is air-gapped. A firewall closes every port that the appliance does not open itself. sshd takes keys only.

No pre-auth remote code execution was found. The external attacker reaches 5 things: the admin UI (8443), the
haproxy frontends (8080 and the load balancer ports of apps), sshd, ICMP and VRRP. The worst paths start after a
login, or from a compromised app pod.

## Method

- Read: the iptables and ip6tables rules, both nginx configs, haproxy, keepalived, the k3s config, etcd, Patroni,
  Postgres client auth, every backend blueprint and its access checks, the manifest rules, the image upload, the
  kernel argument rules, the iPXE and bootstrap token flow, the UI scripts (HTML sinks), the installer secret
  handling, and the backup file modes.
- Tested: `manifest_rules.render` accepted all 4 escalation manifests of finding 1 (run on the Mac with the
  project venv).
- Tested on a VM, 2026-12-30: one admin node (HA_POSTURE=single, k3s v1.37.4) and one Alpine worker, all through
  the app API as a UI user:
  - Finding 1: a `ClusterRoleBinding` of `cluster-admin` to `default:default` was applied, and `kubectl auth can-i
    create pods -n kube-system` then answered yes for that account.
  - Finding 2: a Service with `externalIPs: [<external VIP>]` and port 8443 made the admin UI unreachable (curl
    gave 000) until the Service was deleted. A Service with `externalIPs: [10.10.0.1]` and port 5432 sent a new
    TCP connection from admin1 to 10.10.0.1:5432 to a pod, which answered with its own banner.
  - Finding 3: a busybox pod on the worker got an iPXE script with a bootstrap URL from
    `http://<admin internal address>/ipxe/node?mac=<worker MAC>`, and 10 s later read the bootstrap script
    (24,517 bytes), which held the k3s agent token. Each such fetch also uses up the worker's current token.

## Findings, worst first

| # | Severity | Attacker needs | Finding |
|---|---|---|---|
| 1 | High (critical once roles exist) | a UI login | App manifests are applied as cluster-admin, and the rules miss several escalations |
| 2 | High | a UI login | A Service with `externalIPs` captures traffic to the admin UI and to Postgres |
| 3 | High | code execution in any app pod | A pod gets the k3s agent token through its own node's bootstrap URL |
| 4 | Medium | a host on the external LAN | VRRP on the external interface has no authentication and no source filter |
| 5 | Medium | a host on the path to the UI | The admin UI certificate is self-signed, and operators cannot check it |
| 6 | Medium | root on one worker | Boot files are plain HTTP, Postgres has no TLS, and internal VRRP is open |
| 7 | Low | many client addresses | Login guessing is limited per address, not per user |
| 8 | Low | code execution in the backend | The backend unit has no systemd sandbox |
| 9 | Info | network access to 8443 | nginx shows its version, and the UI sends no HSTS |

### 1. App manifests run as cluster-admin, and the rules have gaps

The join service applies every app manifest with the k3s admin kubeconfig (`reconciler/admin_join/ops.py`
`_dry_run_and_apply`, `reconciler/admin_join/k8s.py`). `appliance_common/manifest_rules.py` refuses
privileged containers, the host namespaces, hostPath pod volumes, hostPort and extra capabilities. It accepts any
other object. These 4 manifests pass `render()` today:

- A `ClusterRoleBinding` of `cluster-admin` to the app's ServiceAccount. A normal pod with that account then creates a
  privileged pod on an admin node, which gives root on the node, the etcd CA and every secret.
- A `PersistentVolume` with `hostPath: /`. A claim and a normal pod then mount the root filesystem of a worker. The
  rules check hostPath only in pod volumes.
- A Deployment in `kube-system` with `serviceAccountName` set to a controller account and `tolerations: [{operator:
  Exists}]`. The rules check neither the namespace, the account nor the tolerations.
- A Service with `externalIPs` (finding 2).
- A pod in an app with no pool (`"pool": null`, a cluster app) that sets `nodeName: admin1` and tolerates the
  control-plane taint. `render()` returns before the `nodeName` check when the pool is None
  (`appliance_common/manifest_rules.py` line 108), so the pod skips the scheduler and runs on an admin node.

Every UI user is a full admin today, so this turns a stolen session into root on every admin node. With roles
(a "deploy apps only" user), it is a direct privilege escalation.

Fix, in order of value:

1. Give each app its own namespace, set by the appliance, and refuse `metadata.namespace` values other than that one.
2. Apply app manifests as a per-app ServiceAccount with a namespaced Role (`kubectl --as=system:serviceaccount:...`).
   RBAC then refuses cluster objects (ClusterRoleBinding, PersistentVolume, webhooks, CRDs) without a denylist.
3. Label each app namespace `pod-security.kubernetes.io/enforce=baseline` (or `restricted`). Kubernetes then refuses
   hostPath, privileged containers and host namespaces itself. Keep `manifest_rules` for early, readable errors.
4. Refuse `serviceAccountName` other than the app's own, `tolerations` of the control-plane taint, and Service
   `externalIPs`.
5. Run the `nodeName` check for cluster apps too, before the pool test.

Status 2026-12-31: fixes 1 to 5 are built. Fix 2 is one account, `kube-system/appliance-app-applier`, bound to
every right in each app namespace, with cluster-wide read on the built-in kinds except Secrets, write on CRDs,
ClusterRoles and their bindings and three more cluster kinds, and the custom resources of app CRDs. The manifest
rules and the account refuse webhooks, admission policies, APIService, RuntimeClass and CSIDriver. The rules refuse
hostPath and local PersistentVolumes, and the join service applies the other ones as cluster-admin, so the account
holds no PersistentVolume write to pass on. Fix 3 is Pod Security `baseline`, and the admission policy `appliance-app-pods` refuses admin
node tolerations and `nodeName` for runtime pods. Fix 4 is built without the `serviceAccountName` check: an app's
own namespace holds every account it can name. appliertest checks the account, the labels, a refused cluster-admin
binding and an operator CRD.

### 2. Service externalIPs capture the admin UI and Postgres

kube-proxy runs on the admin nodes and writes DNAT rules for every `externalIPs` entry in `PREROUTING` and in
`OUTPUT` (Kubernetes CVE-2020-8554, fixed only by an admission policy). `nodeport-addresses` does not cover
externalIPs. An app Service with `externalIPs: [<external VIP>]` and port 8443 sends the admin UI logins of every
user to the app's pod. One with `externalIPs: [10.10.0.1]` and port 5432 redirects the backend, Kea and the
reconcilers on the admin nodes to a fake Postgres. libpq sends the password in clear text when the server asks for
it, so the fake server learns the database passwords.

Fix: refuse `spec.externalIPs` in `manifest_rules` and in the join service's second check, and add a
`ValidatingAdmissionPolicy` that refuses it cluster-wide (k3s 1.30 and later have the API). Set
`require_auth=scram-sha-256` in every DSN, or `sslmode=verify-full` after finding 6.

Status 2026-12-30: app manifests refuse `spec.externalIPs`, and the installer applies the
ValidatingAdmissionPolicy `appliance-no-external-ips`, which refuses it for kubectl and controllers too. The DSN
part moves to finding 6: `require_auth` needs libpq 16, and Rocky 9 ships libpq 13 and Debian 12 libpq 15.

### 3. A pod gets the k3s agent token

Pod traffic to the internal network leaves the worker with the worker's address (flannel masquerade). The internal
nginx gives `/ipxe/node?mac=<mac>` a bootstrap token when the source address holds the Kea lease of that MAC
(`backend/app/ipxe.py`). A pod therefore asks for its own node's MAC, gets a token, and reads `/bootstrap/<token>`.
The script holds the k3s agent token. The node password of every worker is
`HMAC(agent token, "node-password:" + node_id)` (`backend/app/bootstrap.py` `build_context`), so the pod can compute
the password of any worker.

With the agent token, the attacker joins a k3s agent of their own:

- under a new name with the `appliance/pool` label of any pool, which brings that pool's pods and their secrets to
  the attacker's node, or
- under the name of an existing worker, which passes the node password check.

Fix:

1. Block pod traffic to the internal admin services on each worker: the bootstrap script adds
   `-s <pod CIDR> -d <internal CIDR> -p tcp --dport 80 -j DROP` (and UDP 67 and 69) to the worker's FORWARD chain.
   Pods still reach the k3s API through the Service address.
2. Issue a bootstrap token only to a boot: refuse `/ipxe/node` for a node that reported in during the last few
   minutes, unless a reboot operation of that node is open.
3. Give each boot a short-lived k3s join token (`k3s token create --ttl 15m`) in place of the cluster agent token,
   and use a random per-node password stored in `worker_nodes` in place of the HMAC.

Status 2026-12-30: fixes 1 and 3 are built. Fix 1 drops every new pod connection to the internal network except
TCP 6443 (the k3s API) and 10250 (the kubelets, for metrics-server), so Postgres is closed to pods too. Fix 3
creates a bootstrap token per boot through a service account that may only create Secrets in kube-system. Workers
made before migration 0033 keep their HMAC password, which k3s holds the hash of. On a VM, a pod on the worker
no longer gets a boot script and still reaches the API and DNS. Fix 2 is not built.

Status 2026-12-31: fix 2 and the pool label are built. `/ipxe/node` refuses a configured worker (HTTP 409) while
k3s calls its node Ready, unless a reboot op of it is open. k3s judges Ready with its own clock, so a wrong worker
clock does not matter. The pool key is now `node-restriction.kubernetes.io/appliance-pool`, which the NodeRestriction
admission plugin keeps kubelets from setting. k8s-node-sync sets it only on the node whose name the worker booted
with (`worker_nodes.k8s_name`, migration 0035), and k3s ties that name to the node password of the row. A node that
joined under a name of its own gets no pool. poolstest checks the label, a kubelet's refused label, a stray label
removed and the 409.

### 4. VRRP on the external interface

`templates/config/iptables.j2` accepts protocol 112 from any host on the external interface, and
`templates/config/keepalived.j2` uses multicast without authentication. A host on the external LAN sends adverts
with priority 255 for the external VRID. Every admin node goes to BACKUP and drops the external VIP, which stops the
admin UI and every app load balancer. The attacker can then answer ARP for the VIP, which leads to finding 5.

Fix: use `unicast_src_ip` and `unicast_peer` with the external addresses of the admin nodes (stored per node, as
the interface names are now), and accept protocol 112 on the external interface only from those addresses. Do the same on the
internal side for finding 6.

Status 2026-12-30: fixed differently. VI_EXTERNAL sends its adverts on the internal interface and keeps the VIP on
the external one, with `track_interface` on the external link. The external interface accepts no protocol 112, and
the internal one only from the admin address range. No peer list is needed. A host on the external LAN can still
answer ARP for the VIP, which only switch ARP protection or finding 5 stops.

### 5. Self-signed admin UI certificate

The installer makes a 10-year self-signed certificate with `CN=<hostname>` and no subjectAltName
(`installer/ansible/roles/admin_backend/tasks/main.yml`). The installer prints no fingerprint, and the docs do not
ask the operator to check one. Operators click through the browser warning, so an attacker on the path (ARP
spoofing, or finding 4) shows their own certificate and collects passwords and session cookies.

Fix: print the SHA-256 fingerprint at the end of install and join, add it to `docs/install.md`, add
`subjectAltName=IP:<external VIP>`, and accept an operator certificate and key (an `ADMIN_UI_CERT` and
`ADMIN_UI_KEY` input, copied to every admin node by the join).

Status 2026-12-30: the operator certificate is built differently. The Admin page takes an uploaded certificate and
key, or gets one by ACME with a DNS-01 challenge and renews it (lego, `reconciler/acme_renew.py`). Every admin node
installs it from the database (`reconciler/tls_sync.py`), so a join copies nothing. The self-signed certificate
stays the default until an operator sets one. The fingerprint print and the subjectAltName of the self-signed
certificate are not done.

### 6. Root on one worker reaches every other worker and the database

The internal network has no protection against a node of its own:

- iPXE loads the kernel, initrd and root image over plain HTTP, with no signature or sum check.
- Postgres accepts SCRAM over plain TCP from the whole internal CIDR (`pg_hba` in
  `installer/ansible/roles/postgres_patroni/templates/config.yml.j2`). A relayed SCRAM login is a live session.
- The internal VRRP instance has the same open adverts as finding 4.

An attacker with root on one worker takes the internal VIP. Every booting worker then runs the attacker's kernel,
and the attacker relays the database logins of the admin nodes.

Fix: unicast VRRP with a source filter (finding 4). Postgres TLS (`hostssl` lines, server certificate from the etcd
CA, `sslmode=verify-full` in the DSNs). For boot files, serve them over HTTPS with the CA built into the iPXE binary,
or check each file with iPXE `imgverify` against a signature made at upload.

### 7. Login guessing across many addresses

`backend/app/auth.py` counts failures per username and client address: 20 in 15 minutes, and nginx allows 10 login
posts a minute per address. One address gets about 1,900 guesses a day. 1,000 addresses get 1.9 million. Passwords
need 8 characters, with no other rule.

Fix: add a per-username delay that grows with the failures from all addresses (a delay, so an attacker cannot lock
the real admin out), raise the minimum to 12 characters, and log the 429s to the audit log.

### 8. No systemd sandbox on the backend

`k8s-admin-backend.service.j2` runs gunicorn as `k8s-backend` with no `NoNewPrivileges`, `ProtectSystem`,
`PrivateTmp` or `ProtectHome`. Code execution in the backend can write any file that the user owns.

Fix: add `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ReadWritePaths=/srv/ipxe/images`, `PrivateTmp=yes`,
`ProtectHome=yes` and `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`. Then run userstest and uploadtest.

Status 2026-12-30: fixed with those 6 settings, and `ReadWritePaths` is `{{ ipxe_root }}/images`. userstest,
uploadtest and acmetest pass, and acmetest checks the settings.

### 9. Information

The external nginx does not set `server_tokens off`, so error pages show the nginx version. The UI sends no
`Strict-Transport-Security` header. 8443 has no plain HTTP listener, so the missing HSTS header matters only after
finding 5 is fixed.

Status 2026-12-30: fixed. The external nginx sets `server_tokens off` and sends `Strict-Transport-Security:
max-age=31536000` on every answer. A browser ignores the header while the certificate is self-signed. acmetest
checks both.

## Checked and found sound

- Only the external nginx path reaches the backend: `X-Appliance-Proxy` must match a secret in a 0600 file, and the
  backend listens on 127.0.0.1.
- Worker routes need `X-Appliance-Listener: internal`, which the external nginx overwrites with `external`, and the
  external nginx also returns 404 for their prefixes.
- Every non-GET `/api` request must come from the same origin. The session cookie is `Secure`, `HttpOnly` and
  `SameSite=Strict`, and login clears the old session.
- The UI scripts build pages with `textContent`. The `innerHTML` uses hold fixed strings only, and the CSP allows
  scripts from the appliance only.
- Image uploads take file names from a strict pattern, stage under 0700 directories, and check sizes and sums.
  Kernel arguments refuse control characters, `$` and the iPXE command separators.
- NodePorts do not open on admin nodes (`nodeport-addresses=192.0.2.1/32`). etcd needs client certificates. The
  Patroni REST API needs a password for every POST.
- The installer keeps the admin password in a 0600 file that it deletes after the play. Backups are 0700 and owned
  by root. The appliance SSH key of root is limited to the admin address block with `from=`.
