"""Runs one join or node operation."""
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
import uuid

import yaml

from appliance_common import manifest_rules, reservations, tokens

from .ansible import PLAY_INPUTS, build_inventory, joiner_priority, run_playbook
from .db import admin_nodes
from .errors import OpFailed
from .etcd import etcd_unhealthy, etcdctl
from .k8s import DRAIN_TIMEOUT, POWEROFF_WAIT, REBOOT_WAIT, boot_ids, host_job, k8s_nodes, kubectl, kubectl_result
from .queue import _update, set_op, set_row

log = logging.getLogger("admin-join")


def drain(name):
    """Cordon and drain one k3s node. A drain that cannot finish uncordons it and changes nothing."""
    kubectl("cordon", name)
    proc = subprocess.run([shutil.which("k3s") or "/usr/local/bin/k3s", "kubectl", "drain", name,
                           "--ignore-daemonsets", "--delete-emptydir-data", "--timeout=%ds" % DRAIN_TIMEOUT],
                          capture_output=True, text=True, timeout=DRAIN_TIMEOUT + 60)
    if proc.returncode != 0:
        kubectl("uncordon", name, check=False)
        raise OpFailed("drain of %s did not finish, the node stays in service: %s"
                       % (name, (proc.stderr or proc.stdout).strip()[-800:]))


def remove_worker(conn, me, op_id, node_id, force):
    """Drain, power off, then delete the k3s node, lease, tokens and rows. Every step may repeat."""
    # The id goes into a label selector and into DELETE statements.
    node_id = str(uuid.UUID(node_id))
    with conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM worker_nodes WHERE node_id::text = %s", (node_id,))
        row = cur.fetchone()
        # The name the UI showed when the operator asked for the removal.
        cur.execute("SELECT target_name FROM node_ops WHERE op_id = %s", (op_id,))
        name = cur.fetchone()[0] or node_id
        cur.execute("SELECT mac::text FROM worker_node_mac_history WHERE node_id::text = %s "
                    "UNION SELECT current_mac::text FROM worker_nodes WHERE node_id::text = %s", (node_id, node_id))
        macs = [r[0] for r in cur.fetchall()]
    done = []
    for name, ready in k8s_nodes(node_id).items():
        set_op(conn, op_id, progress="draining %s" % name)
        drain(name)
        job = "appliance-poweroff-%s" % node_id[:8]
        if ready:
            set_op(conn, op_id, progress="powering off %s" % name)
            kubectl("delete", "job", "-n", "kube-system", job, "--ignore-not-found")
            kubectl("apply", "-f", "-", stdin=json.dumps(host_job(job, name, "poweroff")))
            end = time.monotonic() + POWEROFF_WAIT
            while k8s_nodes(node_id).get(name):
                if time.monotonic() > end:
                    raise OpFailed("%s still reports Ready %d s after the poweroff job started, see job %s "
                                   "in kube-system" % (name, POWEROFF_WAIT, job))
                time.sleep(5)
        set_op(conn, op_id, progress="deleting k3s node %s" % name)
        kubectl("delete", "job", "-n", "kube-system", job, "--ignore-not-found")
        kubectl("delete", "node", name, "--ignore-not-found")
        kubectl("delete", "secret", "-n", "kube-system", "%s.node-password.k3s" % name, "--ignore-not-found")
        done.append(name)
    tokens.revoke_for_node(conn, node_id)
    with conn, conn.cursor() as cur:
        for mac in macs:
            reservations.unreserve(cur, mac)
            cur.execute("DELETE FROM lease4 WHERE hwaddr = decode(replace(%s, ':', ''), 'hex')", (mac,))
        cur.execute("DELETE FROM worker_node_mac_history WHERE node_id::text = %s", (node_id,))
        cur.execute("DELETE FROM worker_nodes WHERE node_id::text = %s", (node_id,))
    what = "worker %s removed" % name
    if row is None:
        what += " (its row was already gone)"
    return what + ("" if not done else ", k3s node %s powered off and deleted" % ", ".join(done))


def reboot_worker(conn, me, op_id, node_id, force):
    """Drain the worker, reboot it with a host job, wait for a new boot ID and Ready, then uncordon it.
    The worker boots over the network and runs its bootstrap again, like after a power cut."""
    node_id = str(uuid.UUID(node_id))
    nodes = boot_ids(node_id)
    if not nodes:
        raise OpFailed("no k3s node carries this worker's id, so no reboot job can run on it")
    for name, (ready, boot) in nodes.items():
        if not ready:
            raise OpFailed("%s is not Ready, so a reboot job cannot run on it" % name)
        set_op(conn, op_id, progress="draining %s" % name)
        drain(name)
        job = "appliance-reboot-%s" % node_id[:8]
        set_op(conn, op_id, progress="rebooting %s" % name)
        kubectl("delete", "job", "-n", "kube-system", job, "--ignore-not-found")
        kubectl("apply", "-f", "-", stdin=json.dumps(host_job(job, name, "reboot")))
        end = time.monotonic() + REBOOT_WAIT
        while True:
            ready, now = boot_ids(node_id).get(name, (False, boot))
            if ready and now != boot:
                break
            if time.monotonic() > end:
                raise OpFailed("%s did not come back Ready with a new boot within %d s. It stays cordoned, "
                               "see job %s in kube-system" % (name, REBOOT_WAIT, job))
            time.sleep(5)
        kubectl("delete", "job", "-n", "kube-system", job, "--ignore-not-found")
        kubectl("uncordon", name)
    return "%s rebooted and back in service" % ", ".join(sorted(nodes))


def relabel_worker(conn, me, op_id, node_id, force):
    """Set the labels of the worker's pool on its k3s node and remove the pool labels that went away.
    A worker with no k3s node yet gets them when it boots. node-sync sets the pool key itself, after it checked the
    node name (reconciler/node_sync.py)."""
    node_id = str(uuid.UUID(node_id))
    with conn, conn.cursor() as cur:
        cur.execute("SELECT w.pool, p.labels, w.labels_applied FROM worker_nodes w JOIN node_pools p "
                    "ON p.name = w.pool WHERE w.node_id::text = %s", (node_id,))
        row = cur.fetchone()
    if row is None:
        raise OpFailed("the worker is gone")
    pool, labels, applied = row
    names = list(k8s_nodes(node_id))
    if not names:
        return "no k3s node carries this worker's id, so it gets the labels of pool %s when it boots" % pool
    gone = sorted(set(applied) - set(labels))
    args = ["%s=%s" % kv for kv in sorted(labels.items())] + ["%s-" % k for k in gone]
    for name in names if args else ():
        set_op(conn, op_id, progress="labelling %s" % name)
        kubectl("label", "node", name, "--overwrite", *args)
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE worker_nodes SET labels_applied = %s WHERE node_id::text = %s",
                    (json.dumps(labels), node_id))
    return "pool %s: %d labels set, %d removed on %s" % (pool, len(labels), len(gone), ", ".join(names))


def answers_ssh(ip, timeout=5):
    try:
        socket.create_connection((ip, 22), timeout=timeout).close()
        return True
    except OSError:
        return False


def remove_admin(conn, me, op_id, target, force):
    """Remove an admin node (deprovision plan D2): node-side steps 1 to 6 with remove_admin.yml,
    then the database rows (step 7), then site.yml on the remaining nodes (step 8)."""
    nodes = admin_nodes(conn)
    row = next((n for n in nodes if n[0] == target), None)
    if row is None:
        raise OpFailed("%s is not an admin node" % target)
    if target == me:
        raise OpFailed("a node cannot run its own removal. Request it from another admin node.")
    if len(nodes) == 1:
        raise OpFailed("%s is the last admin node" % target)
    if force:
        return force_remove_admin(conn, me, op_id, nodes, row)
    if not answers_ssh(row[1]):
        raise OpFailed("%s does not answer on %s port 22. If it is dead, remove it with force." % (target, row[1]))
    down = etcd_unhealthy(next(n[1] for n in nodes if n[0] == me))
    if down:
        raise OpFailed("etcd refuses a membership change while a member is down: %s. Start that node, or "
                       "remove a dead node with force first. Nothing was changed." % ", ".join(down))
    return live_remove(conn, me, op_id, nodes, row)


def live_remove(conn, me, op_id, nodes, row):
    """Steps 1 to 6 on the target with remove_admin.yml, then steps 7 and 8. row is
    (node_id, internal_ip, internal_iface, vrrp_priority, ssh_host_key)."""
    target = row[0]
    with open(PLAY_INPUTS) as f:
        cidr = json.load(f)["internal_cidr"]
    vip = str(ipaddress.ip_network(cidr, strict=False).network_address + 1)
    me_row = next(n for n in nodes if n[0] == me)
    inventory, pins = build_inventory(me, [me_row, row])
    progress = lambda text: set_op(conn, op_id, progress=text)  # noqa: E731
    rc, log_path, report = run_playbook("remove_admin.yml", inventory, pins, "remove-%d" % op_id, progress,
                                        {"remove_target": target, "internal_vip": vip})
    if rc != 0:
        raise OpFailed("remove_admin.yml failed (exit %d), log %s on %s:\n%s" % (rc, log_path, me, report))
    return forget_admin(conn, me, op_id, nodes, target)


def forget_admin(conn, me, op_id, nodes, target):
    """Steps 7 and 8: delete the target's rows, then run site.yml on the remaining nodes, which
    rewrites their member lists."""
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM config_apply_status WHERE node_id = %s", (target,))
        cur.execute("DELETE FROM admin_services WHERE node_id = %s", (target,))
        cur.execute("DELETE FROM config_rendered WHERE scope = %s", (target,))
        cur.execute("DELETE FROM config_data WHERE scope = %s", (target,))
        cur.execute("DELETE FROM admin_nodes WHERE node_id = %s", (target,))
    remaining = [n for n in nodes if n[0] != target]
    inventory, pins = build_inventory(me, remaining)
    log.info("op %d: %s removed, running site.yml on %d nodes", op_id, target, len(remaining))
    rc, log_path, report = run_playbook("site.yml", inventory, pins, "remove-%d" % op_id,
                                        lambda text: set_op(conn, op_id, progress=text))
    if rc != 0:
        raise OpFailed("%s is removed, but site.yml on the remaining nodes failed (exit %d), log %s on %s. "
                       "Run install.sh on each remaining node:\n%s" % (target, rc, log_path, me, report))
    return "%s removed. Remaining admin nodes: %s" % (target, ", ".join(n[0] for n in remaining))


FORCE_K3S_TRIES, FORCE_K3S_WAIT = 6, 10


def force_remove_admin(conn, me, op_id, nodes, row):
    """Forced removal of a dead admin node (deprovision plan D3). Nothing runs on the target: the
    operator confirmed it is powered off. It leaves etcd and k3s, then steps 7 and 8 run. Patroni
    drops the dead member once its key expires. The node must be wiped before it is used again."""
    target, ip = row[0], row[1]
    if answers_ssh(ip):
        raise OpFailed("%s answers on %s port 22, so it is not dead. Remove it without force." % (target, ip))
    my_ip = next(n[1] for n in nodes if n[0] == me)
    members = json.loads(etcdctl(my_ip, "member", "list", "-w", "json"))["members"]
    peer = "https://%s:2380" % ip
    member = next((m for m in members if peer in m.get("peerURLs", [])), None)
    down = etcd_unhealthy(my_ip)
    voting = [m for m in members if not m.get("isLearner")]
    healthy = [m for m in voting if not any(u in down for u in m.get("clientURLs", []))]
    # A membership change needs a majority of the current voting members, so the dead one cannot vote.
    if member is not None and len(healthy) <= len(voting) // 2:
        raise OpFailed("only %d of %d etcd members are healthy, no majority to remove %s. Nothing was changed."
                       % (len(healthy), len(voting), target))
    others_down = [u for u in down if "https://%s:2379" % ip != u]
    if member is not None:
        set_op(conn, op_id, progress="removing %s from etcd" % target)
        etcdctl(my_ip, "member", "remove", "%x" % member["ID"])
    set_op(conn, op_id, progress="deleting k3s node %s" % target)
    # Right after the member leaves etcd, the k3s API can fail requests for a few seconds.
    for args in (("node", target), ("secret", "-n", "kube-system", "%s.node-password.k3s" % target)):
        for attempt in range(FORCE_K3S_TRIES):
            try:
                kubectl("delete", *args, "--ignore-not-found")
                break
            except OpFailed:
                if attempt == FORCE_K3S_TRIES - 1:
                    raise
                time.sleep(FORCE_K3S_WAIT)
    message = forget_admin(conn, me, op_id, nodes, target)
    note = "" if not others_down else " Other etcd members are down too: %s." % ", ".join(others_down)
    return message + ". Wipe %s before it is used again.%s" % (target, note)


def cleanup_join(conn, me, op_id, target, force):
    """Clean up the node of a failed join (deprovision plan D4). A join that failed after the etcd
    promotion leaves the node in etcd, Patroni and k3s, with no admin_nodes row. The join row holds
    its address and host key, so the removal paths work on it: remove_admin.yml when it answers,
    the forced path when the operator confirmed it is powered off."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT hostname, host(address), internal_iface, ssh_host_key, state FROM admin_join_tokens "
                    "WHERE join_id = %s", (int(target),))
        join = cur.fetchone()
    if join is None or join[0] is None:
        raise OpFailed("join %s has no request from a node, so there is nothing to clean up" % target)
    hostname, address, iface, host_key, state = join
    if state != "failed":
        raise OpFailed("join %s is %s. Only a failed join is cleaned up." % (target, state))
    nodes = admin_nodes(conn)
    if hostname in [n[0] for n in nodes]:
        raise OpFailed("%s is an admin node. Remove it instead." % hostname)
    if hostname == me:
        raise OpFailed("a node cannot run its own cleanup")
    row = (hostname, address, iface, 0, host_key)
    if force:
        message = force_remove_admin(conn, me, op_id, nodes, row)
    elif not answers_ssh(address):
        raise OpFailed("%s does not answer on %s port 22. If it is gone, clean up with force." % (hostname, address))
    else:
        message = live_remove(conn, me, op_id, nodes, row)
    return "join %s: %s" % (target, message.replace("%s removed" % hostname, "half-joined %s removed" % hostname))


NAME = "[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?"
MANIFEST_TARGET = re.compile(r"^manifest:(%s)/(%s)$" % (NAME, NAME))


def _manifest_target(target):
    """(app, name) of a target such as manifest:shop/web."""
    found = MANIFEST_TARGET.match(target)
    if not found:
        raise OpFailed("bad manifest target %r" % target)
    return found.group(1), found.group(3)


READY_TIMEOUT = int(os.environ.get("MANIFEST_READY_TIMEOUT", "300"))


# App manifests apply as this account, never as cluster-admin (security review finding 1). The installer gives it
# read on the built-in kinds and the cluster kinds that operators need (role k3s_server). Each app namespace binds
# it to every right in that namespace, and each app CRD gives it the custom resources of that CRD. Kubernetes
# refuses a Role, ClusterRole or binding that grants more than the applier holds, so no app gets cluster-admin.
APPLIER = "appliance-app-applier"
APPLY_AS = ("--as", "system:serviceaccount:kube-system:" + APPLIER)
# Kubernetes checks every pod of an app namespace at this level, pods that operators and controllers make included.
# The admission policy appliance-app-pods (role k3s_server) refuses admin node tolerations and nodeName in the
# namespaces with APP_NAMESPACE_LABEL.
POD_SECURITY = "baseline"
APP_NAMESPACE_LABEL = "appliance/app-namespace"
# An APIService with this label value comes from a CRD. Built-in groups carry "onstart", aggregated ones none.
CRD_APISERVICE = ("kube-aggregator.kubernetes.io/automanaged", "true")


def _kubectl_split(verb, flags, text, pv_first, timeout=120):
    """kubectl VERB of text in two calls: the PersistentVolumes as cluster-admin and the other objects as the
    applier. The applier holds no right on PersistentVolumes, so no app account gets one to make a hostPath volume
    at runtime. The manifest rules refuse hostPath and local volumes in the text. Returns (exit code, output) of the
    first call that fails, or of the last one."""
    docs = [d for d in yaml.safe_load_all(text) if d]
    pvs = [d for d in docs if d.get("kind") == "PersistentVolume"]
    rest = [d for d in docs if d.get("kind") != "PersistentVolume"]
    parts = [(pvs, ()), (rest, APPLY_AS)]
    code, output = 0, ""
    for objects, who in (parts if pv_first else parts[::-1]):
        if objects:
            code, output = kubectl_result(verb, *flags, *who, "-f", "-",
                                          stdin=yaml.safe_dump_all(objects, sort_keys=False), timeout=timeout)
            if code != 0:
                break
    return code, output


def _namespace_objects(namespace):
    """The namespace of an app with its Pod Security label, and the binding of the applier to every right in it."""
    return yaml.safe_dump_all([
        {"apiVersion": "v1", "kind": "Namespace",
         "metadata": {"name": namespace, "labels": {"pod-security.kubernetes.io/enforce": POD_SECURITY,
                                                    APP_NAMESPACE_LABEL: "true"}}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
         "metadata": {"name": APPLIER, "namespace": namespace},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "appliance-app-namespace"},
         "subjects": [{"kind": "ServiceAccount", "name": APPLIER, "namespace": "kube-system"}]},
    ], sort_keys=False)


def _prepare_namespace(namespace):
    """None, or why the namespace of the app could not be made ready for the applier. As cluster-admin."""
    code, output = kubectl_result("apply", "-f", "-", stdin=_namespace_objects(namespace))
    return None if code == 0 else "namespace %s could not be prepared: %s" % (namespace, output[-800:])


def _crd_grants(rendered):
    """(ClusterRoles that give the applier the custom resources of the CRDs in rendered, or None, error). A CRD group
    that the API server already serves other than by CRDs is refused, so an app never gets rights on a built-in or
    aggregated API."""
    crds = [d for d in yaml.safe_load_all(rendered) if d and d.get("kind") == "CustomResourceDefinition"]
    if not crds:
        return None, None
    code, output = kubectl_result("get", "apiservices", "-o", "json")
    if code != 0:
        return None, "the API groups could not be read: %s" % output[-800:]
    served = {}
    for item in json.loads(output)["items"]:
        group = item.get("spec", {}).get("group", "")
        crd_backed = (item["metadata"].get("labels") or {}).get(CRD_APISERVICE[0]) == CRD_APISERVICE[1]
        served[group] = served.get(group, True) and crd_backed
    roles = []
    for crd in crds:
        group, plural = crd["spec"]["group"], crd["spec"]["names"]["plural"]
        if not served.get(group, True):
            return None, "CustomResourceDefinition %s has group %s, which the cluster already serves" % (
                crd["metadata"]["name"], group)
        roles.append({"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
                      "metadata": {"name": "appliance-app-crd-%s.%s" % (plural, group),
                                   "labels": {"appliance/app-applier": "true"}},
                      "rules": [{"apiGroups": [group], "verbs": ["*"],
                                 "resources": [plural] + ["%s/%s" % (plural, s) for s in ("status", "scale",
                                                                                         "finalizers")]}]})
    return yaml.safe_dump_all(roles, sort_keys=False), None


def _dry_run_and_apply(conn, op_id, label, content, pool, app, namespace):
    """(rendered, error). error is None when the manifest was applied. The text is rendered again here, because
    the rules of the join service are the ones that count. The namespace of the app is created first, so the server
    side dry run sees it."""
    try:
        rendered = manifest_rules.render(content, pool, app, namespace)
    except manifest_rules.ManifestError as exc:
        return None, str(exc)
    set_op(conn, op_id, progress="namespace %s for %s" % (namespace, label))
    error = _prepare_namespace(namespace)
    if error:
        return None, error
    grants, error = _crd_grants(rendered)
    if error:
        return None, error
    if grants:
        code, output = kubectl_result("apply", "-f", "-", stdin=grants)
        if code != 0:
            return None, "the rights on the custom resources could not be given: %s" % output[-800:]
    set_op(conn, op_id, progress="dry run of %s" % label)
    code, output = _kubectl_split("apply", ("--dry-run=server",), rendered, pv_first=True)
    if code != 0:
        return None, "the server side dry run failed: %s" % output[-800:]
    set_op(conn, op_id, progress="applying %s" % label)
    code, output = _kubectl_split("apply", (), rendered, pv_first=True)
    if code != 0:
        return None, "kubectl apply failed, some objects may be applied: %s" % output[-800:]
    return rendered, None


def _binds_at_once(storage_class):
    """True when a claim of this class binds without a pod. Waiting for a class that binds with the first pod
    (the k3s default local-path) would stall a deploy, because the pod comes in a later manifest."""
    code, output = kubectl_result("get", "storageclass", "-o", "json")
    if code != 0:
        return False
    classes = json.loads(output)["items"]
    if storage_class == "":
        return True
    if storage_class is None:
        found = [c for c in classes
                 if c["metadata"].get("annotations", {}).get("storageclass.kubernetes.io/is-default-class") == "true"]
    else:
        found = [c for c in classes if c["metadata"]["name"] == storage_class]
    return bool(found) and found[0].get("volumeBindingMode", "Immediate") == "Immediate"


def _wait_ready(conn, op_id, label, rendered):
    """None when the claims are bound and the workloads rolled out, else the reason they did not."""
    rollouts, claims = manifest_rules.wait_targets(rendered)
    limit = "--timeout=%ds" % READY_TIMEOUT
    for name, namespace, storage_class in claims:
        if not _binds_at_once(storage_class):
            continue
        set_op(conn, op_id, progress="waiting for claim %s of %s" % (name, label))
        code, output = kubectl_result("wait", "--for=jsonpath={.status.phase}=Bound", "pvc/" + name,
                                      *(["-n", namespace] if namespace else []), limit, timeout=READY_TIMEOUT + 30)
        if code != 0:
            return "claim %s did not bind within %d s: %s" % (name, READY_TIMEOUT, output[-400:])
    for kind, name, namespace in rollouts:
        set_op(conn, op_id, progress="waiting for %s %s of %s" % (kind, name, label))
        code, output = kubectl_result("rollout", "status", "%s/%s" % (kind.lower(), name),
                                      *(["-n", namespace] if namespace else []), limit, timeout=READY_TIMEOUT + 30)
        if code != 0:
            return "%s %s was not ready within %d s: %s" % (kind, name, READY_TIMEOUT, output[-400:])
    return None


def apply_manifest(conn, me, op_id, target, force):
    """Render the manifest, run a server side dry run, then kubectl apply. The text that was applied is kept in
    the column applied, so a delete knows the objects. A text that fails leaves the last applied one in place.
    Objects that an edit removed from the text stay in the cluster."""
    app, name = _manifest_target(target)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT m.content, a.pool, a.namespace FROM manifests m JOIN apps a ON a.name = m.app "
                    "WHERE m.app = %s AND m.name = %s AND m.state = 'checking'", (app, name))
        row = cur.fetchone()
    if row is None:
        return "manifest %s/%s is gone or was not waiting for a check" % (app, name)
    content, pool, namespace = row
    rendered, error = _dry_run_and_apply(conn, op_id, "%s/%s" % (app, name), content, pool, app, namespace)
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE manifests SET state = %s, message = %s, applied = COALESCE(%s, applied), "
                    "updated_at = now() WHERE app = %s AND name = %s AND content = %s",
                    ("invalid" if error else "applied", error, rendered, app, name, content))
    return "%s/%s: %s" % (app, name, error or "applied")


def _app_target(target):
    found = re.match(r"^app:(%s)$" % NAME, target)
    if not found:
        raise OpFailed("bad app target %r" % target)
    return found.group(1)


def deploy_app(conn, me, op_id, target, force):
    """Apply the manifests of the app one after another, and wait after each for its claims and workloads. The
    first failure stops the run and is named in the message of the app. The manifests after it keep their state."""
    app = _app_target(target)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pool, namespace FROM apps WHERE name = %s AND state = 'deploying'", (app,))
        row = cur.fetchone()
        cur.execute("SELECT name, content FROM manifests WHERE app = %s ORDER BY position, name", (app,))
        items = cur.fetchall()
    if row is None:
        return "app %s is gone or was not waiting for a deploy" % app
    pool, namespace = row

    def app_state(state, message):
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE apps SET state = %s, message = %s, updated_at = now() WHERE name = %s",
                        (state, message, app))

    for number, (name, content) in enumerate(items, 1):
        label = "%s/%s (%d of %d)" % (app, name, number, len(items))
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE manifests SET state = 'checking', message = NULL, updated_at = now() "
                        "WHERE app = %s AND name = %s", (app, name))
        rendered, error = _dry_run_and_apply(conn, op_id, label, content, pool, app, namespace)
        if error is None:
            error = _wait_ready(conn, op_id, label, rendered)
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE manifests SET state = %s, message = %s, applied = COALESCE(%s, applied), "
                        "updated_at = now() WHERE app = %s AND name = %s",
                        ("invalid" if error else "applied", error, rendered, app, name))
        if error:
            app_state("failed", "manifest %s: %s" % (name, error))
            raise OpFailed("app %s stopped at manifest %s (%d of %d): %s" % (app, name, number, len(items), error))
    app_state("deployed", None)
    return "app %s deployed: %d manifests" % (app, len(items))


def delete_app(conn, me, op_id, target, force):
    """Delete the objects of the manifests in reverse order, so the Deployment goes before its claim. The namespace
    stays, because other apps may use it. Then delete the rows. A failure keeps the rows, and the operator can try
    again."""
    app = _app_target(target)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT namespace FROM apps WHERE name = %s AND state = 'deleting'", (app,))
        found = cur.fetchone()
        cur.execute("SELECT name, applied FROM manifests WHERE app = %s AND applied IS NOT NULL "
                    "ORDER BY position DESC, name DESC", (app,))
        items = cur.fetchall()
    if found is None:
        return "app %s is gone or was not waiting for a delete" % app
    # The objects go as the applier too, so a manifest that names an object of the system deletes nothing of it.
    # A namespace from before the applier gets its binding here.
    error = _prepare_namespace(found[0]) if items else None
    if error:
        raise OpFailed(error)
    for number, (name, applied) in enumerate(items, 1):
        set_op(conn, op_id, progress="deleting %s/%s (%d of %d)" % (app, name, number, len(items)))
        code, output = _kubectl_split("delete", ("--ignore-not-found",), applied, pv_first=False,
                                      timeout=READY_TIMEOUT + 30)
        if code != 0:
            message = "manifest %s: kubectl delete failed: %s" % (name, output[-800:])
            with conn, conn.cursor() as cur:
                cur.execute("UPDATE apps SET state = 'failed', message = %s, updated_at = now() WHERE name = %s",
                            (message, app))
            raise OpFailed(message)
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM manifests WHERE app = %s", (app,))
        cur.execute("DELETE FROM apps WHERE name = %s AND state = 'deleting'", (app,))
    return "app %s deleted with its objects" % app


def delete_manifest(conn, me, op_id, target, force):
    """Delete the cluster objects of a manifest, then its row. A failure keeps the row, and the operator can
    try again."""
    app, name = _manifest_target(target)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT m.applied, a.namespace FROM manifests m JOIN apps a ON a.name = m.app "
                    "WHERE m.app = %s AND m.name = %s AND m.state = 'deleting'", (app, name))
        row = cur.fetchone()
    if row is None:
        return "manifest %s/%s is gone" % (app, name)
    if row[0]:
        set_op(conn, op_id, progress="deleting the objects of %s/%s" % (app, name))
        error = _prepare_namespace(row[1])
        if error:
            raise OpFailed(error)
        # The objects of a namespace go with the namespace, so a delete may report them as gone.
        code, output = _kubectl_split("delete", ("--ignore-not-found", "--wait=false"), row[0], pv_first=False)
        if code != 0:
            with conn, conn.cursor() as cur:
                cur.execute("UPDATE manifests SET message = %s WHERE app = %s AND name = %s",
                            (output[-800:], app, name))
            raise OpFailed("kubectl delete failed: %s" % output[-800:])
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM manifests WHERE app = %s AND name = %s AND state = 'deleting'", (app, name))
    return "manifest %s/%s deleted with its objects" % (app, name)


# kind -> function(conn, me, op_id, target, force) that returns the done message or raises OpFailed.
def delete_namespace(conn, me, op_id, target, force):
    """Delete the namespace in the cluster with what is left in it, then its row. An app that uses it stops the op."""
    found = re.match(r"^namespace:([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)$", target)
    if not found:
        raise OpFailed("bad namespace target %r" % target)
    name = found.group(1)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT builtin FROM namespaces WHERE name = %s", (name,))
        row = cur.fetchone()
        cur.execute("SELECT string_agg(name, ', ' ORDER BY name) FROM apps WHERE namespace = %s", (name,))
        users = cur.fetchone()[0]
    if row is None:
        return "namespace %s is gone" % name
    if row[0]:
        raise OpFailed("namespace %s is built in" % name)
    if users:
        raise OpFailed("namespace %s is used by the apps %s" % (name, users))
    set_op(conn, op_id, progress="deleting namespace %s" % name)
    code, output = kubectl_result("delete", "namespace", name, "--ignore-not-found", "--wait=true",
                                  "--timeout=%ds" % READY_TIMEOUT, timeout=READY_TIMEOUT + 30)
    if code != 0:
        raise OpFailed("kubectl delete namespace failed: %s" % output[-800:])
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM namespaces WHERE name = %s AND NOT builtin", (name,))
    return "namespace %s deleted" % name


OP_HANDLERS = {"remove_worker": remove_worker, "remove_admin": remove_admin, "cleanup_join": cleanup_join,
               "relabel_worker": relabel_worker, "reboot_worker": reboot_worker, "apply_manifest": apply_manifest,
               "delete_manifest": delete_manifest, "deploy_app": deploy_app, "delete_app": delete_app,
               "delete_namespace": delete_namespace}


def run_op(conn, me, row):
    op_id, kind, target, force = row
    handler = OP_HANDLERS.get(kind)
    if handler is None:
        raise OpFailed("operation %s is not implemented" % kind)
    log.info("op %d: %s %s%s", op_id, kind, target, " (force)" if force else "")
    message = handler(conn, me, op_id, target, force)
    set_op(conn, op_id, me, state="done", progress="finished", message=message)
    log.info("op %d: done", op_id)


def run_join(conn, me, row):
    join_id, hostname, address, iface, host_key = row
    nodes = admin_nodes(conn)
    down = etcd_unhealthy(next(n[1] for n in nodes if n[0] == me))
    if down:
        set_row(conn, join_id, me, state="failed", progress="finished",
                message="etcd refuses a new member while a member is down: %s. Start that admin node, or "
                        "remove it if it is dead, then run the join command again. Nothing was changed."
                        % ", ".join(down))
        log.warning("join %d: refused, etcd members down: %s", join_id, down)
        return
    prio = joiner_priority(nodes)
    inventory, pins = build_inventory(me, nodes, (hostname, address, iface, host_key), prio)
    log.info("join %d: %s at %s, running site.yml on %d nodes", join_id, hostname, address, len(nodes) + 1)
    rc, log_path, report = run_playbook("site.yml", inventory, pins, "join-%d" % join_id,
                                        lambda text: set_row(conn, join_id, progress=text))
    if rc == 0:
        # One transaction: the member row exists only if this node still held the join.
        with conn, conn.cursor() as cur:
            done = {"state": "done", "progress": "finished", "message": "%s joined" % hostname}
            if not _update(cur, "admin_join_tokens", "join_id", join_id, done, me):
                log.error("join %d: another node took over, %s is not recorded", join_id, hostname)
                return
            cur.execute("INSERT INTO admin_nodes (node_id, hostname, internal_ip, internal_iface, vrrp_priority, "
                        "ssh_host_key) VALUES (%s, %s, %s, %s, %s, %s)",
                        (hostname, hostname, address, iface, prio, host_key))
        log.info("join %d: done", join_id)
    else:
        set_row(conn, join_id, me, state="failed", progress="finished",
                message="site.yml failed (exit %d), log %s on %s:\n%s" % (rc, log_path, me, report))
        log.warning("join %d: failed, exit %d, log %s", join_id, rc, log_path)
