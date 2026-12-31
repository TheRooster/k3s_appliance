"""Rules for the manifests of node pools (feature roadmap 4, specs/manifests-plan.md). The admin backend checks
a manifest with these functions when it is saved, and the join service checks it again before the dry run.
No database and no Flask here."""
import copy

import yaml

from .lb import APP_KEY, OLD_POOL_LABEL
from .lb import POOL_LABEL as POOL_KEY


class ManifestError(ValueError):
    """The manifest breaks a rule. The message is for the operator."""


MAX_BYTES = 256 * 1024
MAX_DOCS = 50
# The taint of the admin nodes (installer role k3s_server). A pod that tolerates it can run on an admin node, which
# holds etcd, Postgres and the k3s server, and where the pod firewall of the workers does not apply.
CONTROL_PLANE_TAINT = "node-role.kubernetes.io/control-plane"
# Capabilities a container may add. Anything else gives it power over the node.
ALLOWED_CAPS = {"NET_BIND_SERVICE"}
# Kinds without a namespace. render() sets the namespace of the app on every other kind. The API server drops the
# namespace of a cluster scoped custom resource, so a kind missing here does no harm.
CLUSTER_KINDS = {"Namespace", "PersistentVolume", "ClusterRole", "ClusterRoleBinding", "StorageClass",
                 "CustomResourceDefinition", "PriorityClass", "IngressClass", "RuntimeClass", "CSIDriver",
                 "ValidatingWebhookConfiguration", "MutatingWebhookConfiguration", "ValidatingAdmissionPolicy",
                 "ValidatingAdmissionPolicyBinding", "APIService"}
# The k3s helm controller installs a chart as cluster-admin, so the pods of the chart would skip every rule here. The
# k3s config turns that controller off too.
REFUSED_GROUPS = {"helm.cattle.io"}
# Kinds that act on every object or every node of the cluster: admission webhooks and policies change or refuse
# objects in kube-system too, an APIService takes over an API group, and RuntimeClass and CSIDriver choose what runs
# on a node. The applier account of the join service holds no rights on them either (security review finding 1).
REFUSED_KINDS = {"MutatingWebhookConfiguration", "ValidatingWebhookConfiguration", "ValidatingAdmissionPolicy",
                 "ValidatingAdmissionPolicyBinding", "MutatingAdmissionPolicy", "MutatingAdmissionPolicyBinding",
                 "APIService", "RuntimeClass", "CSIDriver"}
# Volume sources of a PersistentVolume that are a path on the node. Pod Security does not check PersistentVolumes.
# The join service applies PersistentVolumes as cluster-admin, and the applier account holds no right to write them,
# so no app account can make one at runtime.
NODE_PATH_SOURCES = ("hostPath", "local")
# The label that adds a ClusterRole to the rights of the applier, and the name prefixes of the system roles.
APPLIER_LABEL = "appliance/app-applier"
SYSTEM_PREFIXES = ("appliance-", "system:")
# Pod spec of each workload kind, as a path from the object.
POD_PATHS = {
    "Pod": ("spec",),
    "ReplicationController": ("spec", "template", "spec"),
    "Deployment": ("spec", "template", "spec"),
    "ReplicaSet": ("spec", "template", "spec"),
    "StatefulSet": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"),
    "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}


def parse_documents(text):
    """The YAML documents of text as a list of objects, or raise ManifestError. Anchors and aliases are refused,
    because a small file of nested aliases expands to gigabytes."""
    if not isinstance(text, str) or not text.strip():
        raise ManifestError("the manifest is empty")
    if len(text.encode()) > MAX_BYTES:
        raise ManifestError("the manifest is larger than %d KiB" % (MAX_BYTES // 1024))
    try:
        if any(isinstance(e, yaml.AliasEvent) for e in yaml.parse(text)):
            raise ManifestError("anchors and aliases are not accepted")
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or "invalid YAML"
        mark = getattr(exc, "problem_mark", None)
        raise ManifestError("YAML error: %s%s" % (problem, " (line %d)" % (mark.line + 1) if mark else "")) from None
    if not docs:
        raise ManifestError("the manifest is empty")
    if len(docs) > MAX_DOCS:
        raise ManifestError("a manifest holds at most %d objects" % MAX_DOCS)
    for i, doc in enumerate(docs, 1):
        meta = doc.get("metadata") if isinstance(doc, dict) else None
        if (not isinstance(meta, dict) or not isinstance(doc.get("apiVersion"), str)
                or not isinstance(doc.get("kind"), str) or not isinstance(meta.get("name"), str)):
            raise ManifestError("object %d needs apiVersion, kind and metadata.name" % i)
        if doc["kind"] == "List":
            raise ManifestError("object %d is a List. Write its items as separate objects." % i)
    return docs


def pod_specs(doc):
    """The pod specs inside one object. They are the live dicts, so a change shows in doc."""
    node = doc
    for key in POD_PATHS.get(doc["kind"], ()):
        node = node.get(key) if isinstance(node, dict) else None
    return [node] if isinstance(node, dict) and doc["kind"] in POD_PATHS else []


def check_pod_spec(spec, where):
    """Refuse the settings that give a pod power over its node."""
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(key):
            raise ManifestError("%s sets %s" % (where, key))
    for volume in spec.get("volumes") or []:
        if isinstance(volume, dict) and "hostPath" in volume:
            raise ManifestError("%s uses a hostPath volume" % where)
    for tol in spec.get("tolerations") or []:
        if isinstance(tol, dict) and (tol.get("key") == CONTROL_PLANE_TAINT
                                      or (not tol.get("key") and tol.get("operator") == "Exists")):
            raise ManifestError("%s tolerates the taint of the admin nodes (%s, or every taint)"
                                % (where, CONTROL_PLANE_TAINT))
    for group in ("containers", "initContainers", "ephemeralContainers"):
        for c in spec.get(group) or []:
            if not isinstance(c, dict):
                continue
            ctx = c.get("securityContext") or {}
            if ctx.get("privileged") or ctx.get("allowPrivilegeEscalation"):
                raise ManifestError("%s runs container %s with privileges" % (where, c.get("name", "?")))
            extra = set((ctx.get("capabilities") or {}).get("add") or []) - ALLOWED_CAPS
            if extra:
                raise ManifestError("%s adds the capabilities %s" % (where, ", ".join(sorted(extra))))
            for port in c.get("ports") or []:
                if isinstance(port, dict) and port.get("hostPort"):
                    raise ManifestError("%s uses hostPort %s" % (where, port["hostPort"]))


def render(text, pool, app=None, namespace=None):
    """Check text and return the YAML the cluster receives. A pool manifest gets the nodeSelector
    node-restriction.kubernetes.io/appliance-pool=<pool> in each pod template. With an app, each Service gets the
    label appliance/app=<app>.
    With a namespace, every object of a namespaced kind gets it, and kind Namespace is refused: the appliance
    creates the namespace of the app. Raises ManifestError."""
    docs = copy.deepcopy(parse_documents(text))
    for doc in docs:
        where = "%s %s" % (doc["kind"], doc["metadata"]["name"])
        if doc["apiVersion"].partition("/")[0] in REFUSED_GROUPS:
            raise ManifestError("%s would install a Helm chart outside the checks of the appliance. "
                                "Render the chart and add its objects instead." % where)
        if doc["kind"] in REFUSED_KINDS:
            raise ManifestError("%s is refused: a %s acts on the whole cluster, kube-system included"
                                % (where, doc["kind"]))
        if doc["kind"] == "PersistentVolume" and isinstance(doc.get("spec"), dict):
            for source in NODE_PATH_SOURCES:
                if source in doc["spec"]:
                    raise ManifestError("%s uses a %s volume, a path on the node" % (where, source))
        if APPLIER_LABEL in (doc["metadata"].get("labels") or {}):
            raise ManifestError("%s sets the label %s, which the appliance keeps for itself" % (where, APPLIER_LABEL))
        if doc["kind"] in ("ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding"):
            if doc["metadata"]["name"].startswith(SYSTEM_PREFIXES):
                raise ManifestError("%s has a name of the system (%s)" % (where, ", ".join(SYSTEM_PREFIXES)))
            if "aggregationRule" in doc:
                raise ManifestError("%s sets aggregationRule, which collects the rights of other roles" % where)
        if doc["kind"] == "CustomResourceDefinition":
            group = (doc.get("spec") or {}).get("group") if isinstance(doc.get("spec"), dict) else None
            if not isinstance(group, str) or "." not in group or group.endswith(".cattle.io"):
                raise ManifestError("%s has group %s. An app CRD needs a group of its own, with a dot, outside "
                                    "cattle.io." % (where, group))
        if namespace is not None:
            if doc["kind"] == "Namespace":
                raise ManifestError("%s: the namespace of an app is set on the Apps page, not in a manifest" % where)
            if doc["kind"] not in CLUSTER_KINDS:
                if doc["metadata"].get("namespace", namespace) != namespace:
                    raise ManifestError("%s sets namespace %s. The objects of this app go in namespace %s."
                                        % (where, doc["metadata"]["namespace"], namespace))
                doc["metadata"]["namespace"] = namespace
        if app is not None and doc["kind"] == "Service":
            labels = doc["metadata"].setdefault("labels", {})
            if not isinstance(labels, dict) or labels.get(APP_KEY, app) != app:
                raise ManifestError("%s sets the label %s to another app. The appliance sets that label."
                                    % (where, APP_KEY))
            labels[APP_KEY] = app
        if doc["kind"] == "Service" and isinstance(doc.get("spec"), dict) and doc["spec"].get("externalIPs"):
            # kube-proxy sends traffic for these addresses to the Service on every node, admin nodes included.
            raise ManifestError("%s sets externalIPs, which can take the traffic of any address on the nodes" % where)
        for spec in pod_specs(doc):
            check_pod_spec(spec, where)
            if spec.get("nodeName"):
                raise ManifestError("%s sets nodeName, which skips the scheduler and the node taints" % where)
            if isinstance(spec.get("nodeSelector"), dict) and OLD_POOL_LABEL in spec["nodeSelector"]:
                raise ManifestError("%s selects %s, which workers no longer carry. The appliance sets the pool "
                                    "selector %s." % (where, OLD_POOL_LABEL, POOL_KEY))
            if pool is None:
                continue
            selector = spec.setdefault("nodeSelector", {})
            if not isinstance(selector, dict) or selector.get(POOL_KEY, pool) != pool:
                raise ManifestError("%s selects another pool with %s. The appliance sets that key." % (where, POOL_KEY))
            selector[POOL_KEY] = pool
    return yaml.safe_dump_all(docs, sort_keys=False, default_flow_style=False)


def kinds(text):
    """The kinds of the objects of text, once each, or an empty set when it does not parse."""
    try:
        return {d["kind"] for d in parse_documents(text)}
    except ManifestError:
        return set()


ROLLOUT_KINDS = ("Deployment", "StatefulSet", "DaemonSet")


def wait_targets(rendered):
    """(rollouts, claims) that a deploy waits for after it applied rendered. A rollout is (kind, name, namespace)
    of a workload with pods. A claim is (name, namespace, storage class or None) of a PersistentVolumeClaim.
    The namespace is None when the manifest does not set one."""
    docs = list(yaml.safe_load_all(rendered))
    rollouts = [(d["kind"], d["metadata"]["name"], d["metadata"].get("namespace"))
                for d in docs if d["kind"] in ROLLOUT_KINDS]
    claims = [(d["metadata"]["name"], d["metadata"].get("namespace"), (d.get("spec") or {}).get("storageClassName"))
              for d in docs if d["kind"] == "PersistentVolumeClaim"]
    return rollouts, claims
