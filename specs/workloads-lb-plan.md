# Plan: apps page and load balancers (roadmap feature 5)

Written 2026-12-13 from `specs/ccm-research.md`. The research holds the reasons, the data model, the renders and
the web sources. This file holds the decisions and the steps. Steps go in order, and each ends with a check.

## Decisions to confirm

These come from the research. Nothing is built before the user confirms them.

1. A small Python controller, `k8s-lb-controller`, watches Services and Nodes and writes
   `status.loadBalancer.ingress`. It does not implement the `k8s.io/cloud-provider` interface. k3s already runs
   its own cloud controller without the service controller (`servicelb` is disabled), so no k3s flag changes and a
   crash of the controller never blocks new workers.
2. It runs on every admin node. A Postgres session advisory lock picks the one writer. It adds 0 packages.
3. Its database role `lb_ctl` may change only the `lb` key of the haproxy row and `lb_tcp_ports` in the iptables
   rows of `config_data`. A trigger in migration 0018 enforces it, so migration 0011 stays intact.
4. A Service gets one port on its address per Service port (1024 to 29999, 80 and 443, reserved ports refused).
   Changed 2026-12-13: there are no host routes, no `appliance.io/hostname` and no certificates. An ingress
   controller deployed as an app serves host names and TLS. It takes a Service of type LoadBalancer on ports 80
   and 443 like any other. The roadmap keeps a note to explore Gateway API HTTPRoutes in the listener.
5. Backends are the NodePorts of ready, uncordoned workers in the pool of the app. Addresses come from the Node
   objects, because `node_sync` stores none.
6. The apps panel moves to its own page, `/ui/apps/`, behind the login. A form that builds a Deployment from an
   image is not in the first version.

7. Added 2026-12-13: the load balancers share a pool of external addresses. The operator reserves a CIDR at install
   time (`LB_POOL`, at most 256 addresses) and keeps non-appliance addresses out of it. A port is unique per
   address, so 2 Services can use port 5432 on 2 addresses. A Service names its address with the annotation
   `appliance.io/address` (or `spec.loadBalancerIP`). Without one it gets the first address of the pool where all
   its ports are free, and it keeps that address. Host routes share ports 80 and 443 of the address of their
   Service, and a host name is unique across all addresses. Without `LB_POOL` the pool is the external VIP alone,
   so the code has one path.

## Part A: apps page

P1. Move the apps panel from `/ui/admin/` to `/ui/apps/`: a new `apps.html` and `apps.js`, the same style files,
    a link on the dashboard and the admin page, the old panel removed. Pages need a session as before. Check:
    `appstest.sh` page checks point at the new page, and the admin page no longer holds `id="apps"`.
    The layout needs one look in a browser from the user.

## Part B: load balancers

L0 (done 2026-12-13, answers are in `specs/ccm-research.md`). Check the open items on the VMs and write the answers into `specs/ccm-research.md`:
    NodePorts reachable on the VIP (kube-proxy `nodeport-addresses` defaults to `all`), the result of a haproxy
    reload on a bind conflict, and a pod on a worker reaching the VIP. If NodePorts are open on the VIP, add
    `kube-proxy-arg: [nodeport-addresses=<internal_cidr>]` to the k3s server config.
    Check: 3 written answers, and the config change tested if needed.
L1 (done 2026-12-13, with the address pool). `appliance_common/lb.py`: Service and Node objects to listeners, host routes, refusals and the `lb` data.
    The `appliance/app` label in `manifest_rules.render()`, so a Service maps to its app and pool. Check: unit
    tests for the one port and two port examples of the research, every refusal, and the rendered text passes
    `haproxy -c` where haproxy is installed.
L2 (done 2026-12-13). Migration 0018 (tables `lb_services`, `lb_listeners` with the key (`address`, `port`), `lb_hosts` with an
    `address` column, trigger), role `lb_ctl` and grants. The trigger checks each `lb_tcp_ports` entry against
    `external_tcp_ports` and `external_vip_tcp_ports`. The seed
    keeps the `lb` keys, because it replaces the whole data row today. Check: unit tests for the trigger, and a
    reinstall on the VMs keeps a hand written `lb` key.
L2b (done 2026-12-13). Installer: `LB_POOL` in `install.sh`, `join.sh` and the config file (a CIDR, optional, validated with
    `validate_pool()`: it may not hold the external VIP or an admin node address, and may not overlap the internal
    network. A bad pool stops the install with the message of the check). The
    pool addresses go into `VI_EXTERNAL`, one `virtual_ipaddress` line each, so the VIP and the pool share one
    failover unit. Then `lb_pool` goes into the haproxy and iptables data. Check: on the VMs the master holds
    every pool address on the external interface, the backup holds none, and a failover moves all of them.
L3 (done 2026-12-13). `haproxy.j2` (`bind {{ l.address }}:{{ l.port }}`) and `iptables.j2` (`lb_tcp_ports` entries are
    `{address, port}`, with `-d <address>`) gain `lb is defined` sections. Check: with no `lb` key the rendered files are
    byte for byte the old ones on the VMs.
L4 (done 2026-12-13). `reconciler/lb_controller.py`: list, watch, relist on HTTP 410, advisory lock, data writes, status patch,
    events. Installer role `lb_controller` (user, service account, RBAC, token, unit). Port mode only. Check:
    steps 1 to 6 and 9 of the test plan.
L4b (done 2026-12-13). Host routes dropped. `lb.py`, the controller and the tests lose the host name, TLS and
    certificate code. Ports 80 and 443 are open to a Service. Migration 0019 drops `lb_hosts`. Steps 7 and 8 of the
    test plan are gone, and so is step L6.
L5 (done 2026-12-13). The internal VIP rule (L0: pods cannot reach the pool addresses), and a listener check after each apply (L0: a
    reload with a bind conflict reports success). Check: a pod on the worker reaches a pool address, and a
    listener that haproxy did not bind shows in `lb_services` and as an Event.
L7 (done 2026-12-13). Two read-only views of the load balancers, from one API `GET /api/load-balancers` (the backend role already
    reads `lb_services` and `lb_listeners`). Decided 2026-12-13: status belongs on the dashboard and configuration
    belongs with the apps.
    - Dashboard, status: a panel with one row per Service of type LoadBalancer. It shows the namespace and name,
      the app, the state (`active`, `refused`, `ignored`), the reason and message (such as `PortReserved` or
      `ListenerMissing`), the address and the ports, plus the haproxy apply status of each admin node.
    - Apps page, configuration: under each app, the Services that it publishes with their address, each port and its
      NodePort, the pool the backends come from, and the annotations that matter (`appliance.io/address`,
      `appliance.io/proxy-protocol`). A link opens the manifest of the Service, because the Service is the
      configuration.
    Check: a refused Service shows its message on the dashboard and its configuration under its app.
L8 (done 2026-12-13, `lbtest.sh` passed on the running cluster in 2 parts, not from a fresh install). Test plan steps 10 and 11, the full `lbtest.sh`, `docs/architecture.md` (service and ports tables),
    `docs/operations.md` and the roadmap status. Check: `lbtest.sh` passes from a fresh cluster.

The test plan (11 steps for `testenv/tests/lbtest.sh`) is section 7 of the research.

## Limits and risks

- A tenant must not claim port 6443 or a port of another app on the same address. The controller refuses both and
  writes the reason into an Event and into `lb_services.message`.
- A bind conflict may pass `haproxy -c` and the reload. L0 settles it, and L4 checks the listeners after apply.
- Pods on workers cannot reach the pool addresses today, because every rule for them names the external interface.
  L5 adds the internal rule.
- A worker that leaves the pool or is deprovisioned drops out of the backends at the next watch event. The status
  stays.
