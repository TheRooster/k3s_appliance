"""Checks of one manifest of an app (feature roadmap 4, specs/manifests-plan.md). The appliance refuses unsafe pods
and adds the pool nodeSelector of the app to every pod template. The routes are in apps.py. No database here."""
import re

from appliance_common import manifest_rules as rules

from .validate import Invalid

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,48}[a-z0-9])?$")
MAX_BYTES = rules.MAX_BYTES


def parse_documents(text):
    try:
        return rules.parse_documents(text)
    except rules.ManifestError as exc:
        raise Invalid(str(exc)) from None


def render(text, pool, app=None):
    """Check text and return the YAML the cluster receives. Raises Invalid."""
    try:
        return rules.render(text, pool, app)
    except rules.ManifestError as exc:
        raise Invalid(str(exc)) from None


def check_name(name, what="manifest"):
    if not NAME.match(name):
        raise Invalid("a %s name is 1 to 50 characters: lowercase letters, digits and dashes" % what)


def parse_content(name, body, pool, app=None):
    """The YAML text of a PUT body for the manifest name of an app in pool, or raise Invalid."""
    check_name(name)
    if not isinstance(body, dict) or not isinstance(body.get("content"), str):
        raise Invalid("content is required")
    render(body["content"], pool, app)
    return body["content"]
