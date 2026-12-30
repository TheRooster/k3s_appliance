"""Checks of one manifest of an app (feature roadmap 4, specs/manifests-plan.md). The appliance refuses unsafe pods,
adds the pool nodeSelector of the app to every pod template and puts every namespaced object in the app's namespace.
The routes are in apps.py. No database here."""
import re

from appliance_common import manifest_rules as rules

from .validate import Invalid

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$")
MAX_BYTES = rules.MAX_BYTES
MAX_NEW = 50
# What a manifest can be about. The apps page has a template for each.
TYPES = ("PersistentVolume", "PersistentVolumeClaim", "ConfigMap", "Secret", "Service", "Ingress",
         "Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob")
OTHER = "Other"


def parse_documents(text):
    try:
        return rules.parse_documents(text)
    except rules.ManifestError as exc:
        raise Invalid(str(exc)) from None


def render(text, pool, app=None, namespace=None):
    """Check text and return the YAML the cluster receives. Raises Invalid."""
    try:
        return rules.render(text, pool, app, namespace)
    except rules.ManifestError as exc:
        raise Invalid(str(exc)) from None


def check_name(name, what="manifest"):
    if not NAME.match(name):
        raise Invalid("a %s name is 1 to 50 characters: lowercase letters, digits and dashes" % what)


def parse_content(name, body, pool, app=None, namespace=None):
    """The YAML text of a PUT body for the manifest name of an app in pool and namespace, or raise Invalid."""
    check_name(name)
    if not isinstance(body, dict) or not isinstance(body.get("content"), str):
        raise Invalid("content is required")
    render(body["content"], pool, app, namespace)
    return body["content"]


def manifest_type(text, want=None):
    """The type of the manifest text. A wanted type must be the kind of at least one of its objects. Without one,
    the type is the kind that all objects share, or Other."""
    kinds = list(dict.fromkeys(d["kind"] for d in parse_documents(text)))
    if want is None:
        return kinds[0] if len(kinds) == 1 and kinds[0] in TYPES else OTHER
    if want != OTHER and want not in TYPES:
        raise Invalid("type is one of %s" % ", ".join(TYPES + (OTHER,)))
    if want != OTHER and want not in kinds:
        raise Invalid("the type is %s, but the YAML holds %s" % (want, ", ".join(kinds)))
    return want


def parse_type(body):
    """The type of a checked PUT body, or raise Invalid."""
    want = body.get("type")
    if want is not None and not isinstance(want, str):
        raise Invalid("type is a text")
    return manifest_type(body["content"], want)


def parse_new(items, pool, app, namespace=None):
    """The manifests of a new app as a list of (name, type, content) in deploy order, or raise Invalid. The message
    names the manifest."""
    if not isinstance(items, list) or not all(isinstance(m, dict) for m in items):
        raise Invalid("manifests is a list of objects with name, type and content")
    if len(items) > MAX_NEW:
        raise Invalid("a new app takes at most %d manifests" % MAX_NEW)
    out, seen = [], set()
    for number, item in enumerate(items, 1):
        name = item.get("name")
        if not isinstance(name, str):
            raise Invalid("manifest %d needs a name" % number)
        try:
            content = parse_content(name, item, pool, app, namespace)
            kind = parse_type(item)
        except Invalid as exc:
            raise Invalid("manifest %s: %s" % (name or number, exc)) from None
        if name in seen:
            raise Invalid("two manifests have the name %s" % name)
        seen.add(name)
        out.append((name, kind, content))
    return out
