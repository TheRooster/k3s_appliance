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
4. A Service gets one VIP port per Service port (1024 to 29999, reserved ports refused). With the annotation
   `appliance.io/hostname` it gets a host route on ports 80 and 443 instead. `appliance.io/tls` is `terminate`
   (uploaded certificate) or `passthrough`. ACME comes later.
5. Backends are the NodePorts of ready, uncordoned workers in the pool of the app. Addresses come from the Node
   objects, because `node_sync` stores none.
6. The apps panel moves to its own page, `/ui/apps/`, behind the login. A form that builds a Deployment from an
   image is not in the first version.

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
L1. `appliance_common/lb.py`: Service and Node objects to listeners, host routes, refusals and the `lb` data.
    The `appliance/app` label in `manifest_rules.render()`, so a Service maps to its app and pool. Check: unit
    tests for the one port and two port examples of the research, every refusal, and the rendered text passes
    `haproxy -c` where haproxy is installed.
L2. Migration 0018 (tables `lb_services`, `lb_listeners`, `lb_hosts`, trigger), role `lb_ctl` and grants. The seed
    keeps the `lb` keys, because it replaces the whole data row today. Check: unit tests for the trigger, and a
    reinstall on the VMs keeps a hand written `lb` key.
L3. `haproxy.j2` and `iptables.j2` gain `lb is defined` sections. Check: with no `lb` key the rendered files are
    byte for byte the old ones on the VMs.
L4. `reconciler/lb_controller.py`: list, watch, relist on HTTP 410, advisory lock, data writes, status patch,
    events. Installer role `lb_controller` (user, service account, RBAC, token, unit). Port mode only. Check:
    steps 1 to 6 and 9 of the test plan.
L5. Host routes on port 80, the internal VIP rule (L0: pods cannot reach the VIP), and a listener check after
    each apply (L0: a reload with a bind conflict reports success). Check: step 7, and a pod on the
    worker reaches the VIP.
L6. Certificates: table `lb_certs`, upload API in the backend that cannot read keys back, a copy to
    `/etc/haproxy/certs/lb/` on each admin node (mode 0600), a default certificate, terminate and passthrough.
    Check: step 8, and the backend role gets a permission error on `SELECT key_pem`.
L7. Apps page: load balancers per app with state and message, certificate upload. Check: the page shows a refused
    Service with its message.
L8. Test plan steps 10 and 11, the full `lbtest.sh`, `docs/architecture.md` (service and ports tables),
    `docs/operations.md` and the roadmap status. Check: `lbtest.sh` passes from a fresh cluster.

The test plan (11 steps for `testenv/tests/lbtest.sh`) is section 7 of the research.

## Limits and risks

- A tenant must not claim port 6443 or the host name of another app. The controller refuses both and writes the
  reason into an Event and into `lb_services.message`.
- A bind conflict may pass `haproxy -c` and the reload. L0 settles it, and L4 checks the listeners after apply.
- Pods on workers cannot reach the VIP today, because every VIP rule names the external interface. L5 adds the
  internal rule.
- A worker that leaves the pool or is deprovisioned drops out of the backends at the next watch event. The status
  stays.
