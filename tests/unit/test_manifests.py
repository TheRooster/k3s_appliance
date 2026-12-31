import pytest
import yaml
from app import manifests
from app.validate import Invalid

PK = "node-restriction.kubernetes.io/appliance-pool"

DEPLOY = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: web}
spec:
  template:
    spec:
      containers:
        - {name: web, image: nginx}
"""


def pod(doc):
    return yaml.safe_load(doc)["spec"]["template"]["spec"]


def test_a_pool_manifest_gets_the_pool_selector():
    out = manifests.render(DEPLOY, "rack")
    assert pod(out)["nodeSelector"] == {PK: "rack"}
    assert pod(out)["containers"][0]["image"] == "nginx"


def test_a_cluster_manifest_is_left_alone():
    assert "nodeSelector" not in pod(manifests.render(DEPLOY, None))


def test_an_existing_selector_keeps_its_other_keys():
    text = DEPLOY.replace("spec:\n      containers", "spec:\n      nodeSelector: {disk: ssd}\n      containers")
    assert pod(manifests.render(text, "rack"))["nodeSelector"] == {"disk": "ssd", PK: "rack"}


def test_the_same_pool_selector_is_accepted_and_another_is_refused():
    same = DEPLOY.replace("spec:\n      containers",
                          "spec:\n      nodeSelector: {%s: rack}\n      containers" % PK)
    assert pod(manifests.render(same, "rack"))["nodeSelector"] == {PK: "rack"}
    with pytest.raises(Invalid, match="another pool"):
        manifests.render(same, "other")


@pytest.mark.parametrize("pool", ["rack", None])
def test_node_name_is_refused_with_and_without_a_pool(pool):
    text = DEPLOY.replace("spec:\n      containers", "spec:\n      nodeName: n1\n      containers")
    with pytest.raises(Invalid, match="nodeName"):
        manifests.render(text, pool)


@pytest.mark.parametrize("toleration,refused", [
    ("{operator: Exists}", True),
    ("{key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule}", True),
    ("{key: node-role.kubernetes.io/control-plane, operator: Equal, value: ''}", True),
    ("{key: gpu, operator: Exists, effect: NoSchedule}", False),
    ("{key: dedicated, operator: Equal, value: web}", False),
])
@pytest.mark.parametrize("pool", ["rack", None])
def test_a_toleration_of_the_admin_node_taint_is_refused(toleration, refused, pool):
    text = DEPLOY.replace("spec:\n      containers", "spec:\n      tolerations: [%s]\n      containers" % toleration)
    if refused:
        with pytest.raises(Invalid, match="taint of the admin nodes"):
            manifests.render(text, pool)
    else:
        manifests.render(text, pool)


SERVICE = "apiVersion: v1\nkind: Service\nmetadata: {name: s}\nspec:\n  ports: [{port: 80}]\n"


@pytest.mark.parametrize("pool", ["rack", None])
def test_service_external_ips_are_refused(pool):
    manifests.render(SERVICE, pool)
    with pytest.raises(Invalid, match="externalIPs"):
        manifests.render(SERVICE + "  externalIPs: [10.10.0.1]\n", pool)


@pytest.mark.parametrize("kind,path", [
    ("Pod", "spec"), ("DaemonSet", "spec.template.spec"), ("StatefulSet", "spec.template.spec"),
    ("Job", "spec.template.spec"), ("CronJob", "spec.jobTemplate.spec.template.spec")])
def test_every_workload_kind_gets_the_selector(kind, path):
    spec = {"containers": [{"name": "c", "image": "i"}]}
    for key in reversed(path.split(".")):
        spec = {key: spec}
    doc = {"apiVersion": "v1", "kind": kind, "metadata": {"name": "x"}, **spec}
    node = yaml.safe_load(manifests.render(yaml.safe_dump(doc), "rack"))
    for key in path.split("."):
        node = node[key]
    assert node["nodeSelector"] == {PK: "rack"}


def test_objects_without_pods_pass_unchanged():
    text = ("apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n---\n"
            "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata: {a: b}\n")
    assert [d["kind"] for d in yaml.safe_load_all(manifests.render(text, "rack"))] == ["Namespace", "ConfigMap"]


@pytest.mark.parametrize("fragment,message", [
    ("hostNetwork: true", "hostNetwork"), ("hostPID: true", "hostPID"), ("hostIPC: true", "hostIPC"),
    ("volumes: [{name: v, hostPath: {path: /}}]", "hostPath"),
])
def test_pod_level_privileges_are_refused(fragment, message):
    text = DEPLOY.replace("spec:\n      containers", "spec:\n      %s\n      containers" % fragment)
    with pytest.raises(Invalid, match=message):
        manifests.render(text, None)


@pytest.mark.parametrize("ctx,message", [
    ("{privileged: true}", "privileges"), ("{allowPrivilegeEscalation: true}", "privileges"),
    ("{capabilities: {add: [SYS_ADMIN]}}", "SYS_ADMIN")])
def test_container_privileges_are_refused(ctx, message):
    text = DEPLOY.replace("image: nginx}", "image: nginx, securityContext: %s}" % ctx)
    with pytest.raises(Invalid, match=message):
        manifests.render(text, None)


def test_a_bind_capability_and_a_dropped_one_are_allowed():
    caps = "{capabilities: {add: [NET_BIND_SERVICE], drop: [ALL]}}"
    ok = DEPLOY.replace("image: nginx}", "image: nginx, securityContext: %s}" % caps)
    manifests.render(ok, None)


def test_host_port_and_init_container_privileges_are_refused():
    with pytest.raises(Invalid, match="hostPort"):
        port = "image: nginx, ports: [{containerPort: 80, hostPort: 80}]}"
        manifests.render(DEPLOY.replace("image: nginx}", port), None)
    init = DEPLOY.replace(
        "spec:\n      containers",
        "spec:\n      initContainers: [{name: i, image: x, securityContext: {privileged: true}}]\n      containers")
    with pytest.raises(Invalid, match="privileges"):
        manifests.render(init, None)


@pytest.mark.parametrize("text,message", [
    ("", "empty"), ("---\n---\n", "empty"), ("a: [", "YAML error"), ("- a\n- b\n", "needs apiVersion"),
    ("apiVersion: v1\nkind: ConfigMap\n", "needs apiVersion"),
    ("apiVersion: v1\nkind: List\nmetadata: {name: l}\nitems: []\n", "List"),
    ("a: &x [1]\nb: *x\n", "aliases"), (None, "empty"), (5, "empty")])
def test_bad_documents_are_refused(text, message):
    with pytest.raises(Invalid, match=message):
        manifests.parse_documents(text)


def test_size_and_object_count_limits():
    with pytest.raises(Invalid, match="KiB"):
        manifests.parse_documents("# " + "x" * manifests.MAX_BYTES)
    many = "---\n".join("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c%d}\n" % i for i in range(51))
    with pytest.raises(Invalid, match="at most 50"):
        manifests.parse_documents(many)


def test_yaml_error_names_the_line():
    with pytest.raises(Invalid, match=r"line \d"):
        manifests.parse_documents("apiVersion: v1\nkind: [\n")


def test_content_check_needs_a_name_and_content():
    assert manifests.parse_content("web-1", {"content": DEPLOY}, "rack") == DEPLOY
    assert manifests.parse_content("web", {"content": DEPLOY}, None) == DEPLOY
    for name in ("Web", "-web", "web-", "", "a" * 51, "a_b"):
        with pytest.raises(Invalid, match="name"):
            manifests.parse_content(name, {"content": DEPLOY}, None)
    for body in (None, {}, {"content": 5}):
        with pytest.raises(Invalid):
            manifests.parse_content("web", body, None)


def test_content_is_checked_against_the_pool_of_the_app():
    other = DEPLOY.replace("spec:\n      containers",
                           "spec:\n      nodeSelector: {%s: other}\n      containers" % PK)
    manifests.parse_content("web", {"content": other}, None)
    with pytest.raises(Invalid, match="another pool"):
        manifests.parse_content("web", {"content": other}, "rack")


def test_app_names_have_the_same_rule():
    manifests.check_name("shop", "app")
    with pytest.raises(Invalid, match="app name"):
        manifests.check_name("Shop", "app")


def test_the_input_is_not_changed_by_rendering():
    docs = manifests.parse_documents(DEPLOY)
    manifests.render(DEPLOY, "rack")
    assert "nodeSelector" not in docs[0]["spec"]["template"]["spec"]


def test_every_namespaced_object_goes_in_the_namespace_of_the_app():
    from appliance_common import manifest_rules as rules
    text = ("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n---\n"
            "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: b, namespace: shop}\n---\n"
            "apiVersion: storage.k8s.io/v1\nkind: StorageClass\nmetadata: {name: fast}\nprovisioner: x\n")
    docs = list(yaml.safe_load_all(rules.render(text, None, "web", "shop")))
    assert [d["metadata"].get("namespace") for d in docs] == ["shop", "shop", None]


@pytest.mark.parametrize("text,message", [
    ("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a, namespace: kube-system}\n", "go in namespace shop"),
    ("apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n", "set on the Apps page"),
])
def test_another_namespace_and_kind_namespace_are_refused(text, message):
    from appliance_common import manifest_rules as rules
    with pytest.raises(rules.ManifestError, match=message):
        rules.render(text, None, "web", "shop")


def test_kinds_lists_each_kind_once():
    from appliance_common import manifest_rules as rules
    assert rules.kinds(DEPLOY + "---\n" + DEPLOY) == {"Deployment"}
    assert rules.kinds("a: [") == set()


def test_wait_targets_list_workloads_and_claims():
    from appliance_common import manifest_rules as rules
    text = ("apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n---\n"
            "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata: {name: data, namespace: shop}\n"
            "spec: {storageClassName: fast}\n---\n"
            "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata: {name: plain}\nspec: {}\n---\n"
            "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: web, namespace: shop}\n---\n"
            "apiVersion: apps/v1\nkind: StatefulSet\nmetadata: {name: db}\n---\n"
            "apiVersion: batch/v1\nkind: Job\nmetadata: {name: once}\n")
    rollouts, claims = rules.wait_targets(text)
    assert rollouts == [("Deployment", "web", "shop"), ("StatefulSet", "db", None)]
    assert claims == [("data", "shop", "fast"), ("plain", None, None)]


NS = "apiVersion: v1\nkind: Namespace\nmetadata: {name: shop}\n"
CFG = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: cfg}\n"


def test_the_type_must_be_a_kind_in_the_yaml():
    assert manifests.manifest_type(DEPLOY, "Deployment") == "Deployment"
    assert manifests.manifest_type(NS + "---" + DEPLOY, "Deployment") == "Deployment"
    assert manifests.manifest_type(DEPLOY, "Other") == "Other"
    with pytest.raises(Invalid, match="type is Service, but the YAML holds Namespace, Deployment"):
        manifests.manifest_type(NS + "---" + DEPLOY, "Service")
    with pytest.raises(Invalid, match="type is one of"):
        manifests.manifest_type(DEPLOY, "Nope")
    with pytest.raises(Invalid, match="type is a text"):
        manifests.parse_type({"content": DEPLOY, "type": 5})


def test_without_a_type_it_is_the_kind_that_all_objects_share():
    assert manifests.manifest_type(DEPLOY) == "Deployment"
    assert manifests.manifest_type(NS + "---" + DEPLOY) == "Other"
    assert manifests.manifest_type(NS.replace("Namespace", "Gadget")) == "Other"


def test_the_manifests_of_a_new_app_keep_their_order():
    items = [{"name": "cfg", "type": "ConfigMap", "content": CFG}, {"name": "web", "content": DEPLOY}]
    assert manifests.parse_new(items, "rack", "shop", "shop") == [("cfg", "ConfigMap", CFG),
                                                                  ("web", "Deployment", DEPLOY)]
    assert manifests.parse_new([], None, "shop") == []


@pytest.mark.parametrize("items,message", [
    (None, "list"), (["x"], "list"), ([{"content": NS}], "manifest 1 needs a name"),
    ([{"name": "a", "content": NS}, {"name": "a", "content": NS}], "two manifests"),
    ([{"name": "a", "content": NS}, {"name": "b", "content": "a: ["}], "manifest b: YAML error"),
    ([{"name": "a", "type": "Job", "content": NS}], "manifest a: the type is Job"),
    ([{"name": "a", "content": NS}] * 51, "at most 50")])
def test_bad_manifests_of_a_new_app_are_refused(items, message):
    with pytest.raises(Invalid, match=message):
        manifests.parse_new(items, None, "shop")


@pytest.mark.parametrize("version,kind", [("v1", "HelmChart"), ("v1", "HelmChartConfig"), ("v2", "HelmChart")])
@pytest.mark.parametrize("pool", [None, "rack"])
def test_objects_of_the_k3s_helm_controller_are_refused(version, kind, pool):
    chart = "apiVersion: helm.cattle.io/%s\nkind: %s\nmetadata: {name: x, namespace: kube-system}\n" % (version, kind)
    with pytest.raises(Invalid, match="Helm chart outside the checks"):
        manifests.render(NS + "---\n" + chart, pool)


def test_a_helm_chart_in_another_namespace_gets_the_helm_message():
    # An app always has a namespace. The Helm refusal comes before the namespace check, so the error names the cause.
    chart = "apiVersion: helm.cattle.io/v1\nkind: HelmChart\nmetadata: {name: x, namespace: kube-system}\n"
    with pytest.raises(Invalid, match="Helm chart outside the checks"):
        manifests.render(chart, "rack", "site", "shop")


@pytest.mark.parametrize("version,kind", [
    ("admissionregistration.k8s.io/v1", "MutatingWebhookConfiguration"),
    ("admissionregistration.k8s.io/v1", "ValidatingWebhookConfiguration"),
    ("admissionregistration.k8s.io/v1", "ValidatingAdmissionPolicy"),
    ("admissionregistration.k8s.io/v1", "ValidatingAdmissionPolicyBinding"),
    ("admissionregistration.k8s.io/v1beta1", "MutatingAdmissionPolicy"),
    ("apiregistration.k8s.io/v1", "APIService"),
    ("node.k8s.io/v1", "RuntimeClass"),
    ("storage.k8s.io/v1", "CSIDriver"),
])
def test_kinds_that_act_on_the_whole_cluster_are_refused(version, kind):
    with pytest.raises(Invalid, match="acts on the whole cluster"):
        manifests.render("apiVersion: %s\nkind: %s\nmetadata: {name: x}\n" % (version, kind), "rack", "site", "shop")


@pytest.mark.parametrize("source", ["hostPath: {path: /}", "local: {path: /mnt}"])
def test_a_persistent_volume_on_a_node_path_is_refused(source):
    pv = "apiVersion: v1\nkind: PersistentVolume\nmetadata: {name: pv}\nspec:\n  %s\n" % source
    with pytest.raises(Invalid, match="a path on the node"):
        manifests.render(pv, "rack", "site", "shop")


def test_an_nfs_persistent_volume_is_accepted_without_a_namespace():
    pv = "apiVersion: v1\nkind: PersistentVolume\nmetadata: {name: pv}\nspec:\n  nfs: {server: nas, path: /x}\n"
    doc = yaml.safe_load(manifests.render(pv, "rack", "site", "shop"))
    assert doc["spec"]["nfs"] == {"server": "nas", "path": "/x"} and "namespace" not in doc["metadata"]


@pytest.mark.parametrize("doc,message", [
    ("kind: ClusterRole\nmetadata: {name: appliance-app-applier}\n", "name of the system"),
    ("kind: ClusterRoleBinding\nmetadata: {name: 'system:x'}\n", "name of the system"),
    ("kind: ClusterRole\nmetadata: {name: op}\naggregationRule: {clusterRoleSelectors: []}\n", "aggregationRule"),
    ("kind: ClusterRole\nmetadata: {name: op, labels: {appliance/app-applier: 'true'}}\n", "keeps for itself"),
])
def test_roles_that_reach_the_rights_of_the_applier_are_refused(doc, message):
    with pytest.raises(Invalid, match=message):
        manifests.render("apiVersion: rbac.authorization.k8s.io/v1\n" + doc, "rack", "site", "shop")


def test_an_operator_cluster_role_is_accepted():
    role = ("apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: op}\n"
            "rules: [{apiGroups: [example.com], resources: [widgets], verbs: [get]}]\n")
    assert "widgets" in manifests.render(role, "rack", "site", "shop")


@pytest.mark.parametrize("group", ["apps", "helm.cattle.io", "k3s.cattle.io", None])
def test_a_crd_in_a_system_group_is_refused(group):
    crd = ("apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata: {name: x}\n"
           "spec: {group: %s, names: {plural: x, kind: X}}\n" % (group or "null"))
    with pytest.raises(Invalid, match="needs a group of its own"):
        manifests.render(crd, "rack", "site", "shop")


def test_the_old_pool_key_is_refused_with_a_pointer_to_the_new_one():
    text = DEPLOY.replace("spec:\n      containers",
                          "spec:\n      nodeSelector: {appliance/pool: rack}\n      containers")
    with pytest.raises(Invalid, match="appliance/pool, which workers no longer carry"):
        manifests.render(text, "rack")
