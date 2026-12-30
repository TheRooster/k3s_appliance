"""Objects, actions and grants (specs/permissions-plan.md). A role holds grants (object, action, scope), a user holds
roles. A grant covers a request when its object is the object or *, its action is the action or *, and its scope is *
or the scope of the request. auth.guard_api loads the grants of the user into g.grants at every request and refuses a
request whose route needs a permission that no grant gives for any scope. A route then checks the scope of the
object it touches with require(). The functions above load() touch no database and no Flask."""
from flask import g, jsonify

ACTIONS = ("read", "write", "delete")
# Kinds of manifest objects with a permission of their own. Every other kind is App.Other.
KINDS = ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Service", "Ingress", "ConfigMap", "Secret",
         "PersistentVolumeClaim", "PersistentVolume", "ServiceAccount", "Role", "RoleBinding", "ClusterRole",
         "ClusterRoleBinding", "Other")
# Each object: (its actions, what names its scope or None, what the UI says it covers).
OBJECTS = {
    "Node": (ACTIONS, "pool", "worker nodes: pre-config, pool, reboot, deprovision"),
    "AdminNode": (ACTIONS, None, "admin nodes: joins and removals"),
    "Pool": (ACTIONS, "pool", "pools and the image of a pool"),
    "Image": (ACTIONS, None, "worker images"),
    "Namespace": (ACTIONS, "namespace", "namespaces of apps"),
    "App": (ACTIONS, "namespace", "apps: create, order, deploy, delete"),
    **{"App." + k: (ACTIONS, "namespace", "manifests that hold %s objects" % (
        "other kinds of" if k == "Other" else k)) for k in KINDS},
    "SSHKey": (ACTIONS, None, "SSH keys of waiting workers"),
    "User": (ACTIONS, None, "users and the roles of a user"),
    "Role": (ACTIONS, None, "roles and their permissions"),
    "Certificate": (("read", "write"), None, "the admin UI certificate: upload or ACME"),
    "Audit": (("read",), None, "the activity list"),
    "Status": (("read",), None, "the dashboard"),
    "LoadBalancer": (("read",), None, "load balancers"),
}
ALL = frozenset({("*", "*", "*")})


class Denied(Exception):
    """The user lacks a permission. The app answers 403 with the message."""


def kind_object(kind):
    return "App." + (kind if kind in KINDS else "Other")


def covers(grants, obj, action, scope=None):
    """True when a grant covers obj and action for scope. scope None asks whether any scope is covered."""
    return any(o in (obj, "*") and a in (action, "*") and (scope is None or s in (scope, "*")) for o, a, s in grants)


def holds_all(grants, wanted):
    """True when grants cover every grant of wanted, as wide as it is: a wanted * needs a held *."""
    return all(covers(grants, o, a, s) for o, a, s in wanted)


def check_grant(item):
    """(object, action, scope) of a grant from the API, or ValueError."""
    if not isinstance(item, dict):
        raise ValueError("a permission is an object with object, action and scope")
    obj, action, scope = item.get("object"), item.get("action"), item.get("scope", "*")
    if obj not in OBJECTS:
        raise ValueError("unknown object %r. Objects: %s" % (obj, ", ".join(OBJECTS)))
    actions, scoped, _ = OBJECTS[obj]
    if action not in actions:
        raise ValueError("%s has the actions %s" % (obj, ", ".join(actions)))
    if not isinstance(scope, str) or not scope or len(scope) > 63:
        raise ValueError("scope is * or a name")
    if scope != "*" and scoped is None:
        raise ValueError("%s has no scope. Use *." % obj)
    return obj, action, scope


def load(cur, username):
    """The grants of the user's roles."""
    cur.execute("SELECT p.object, p.action, p.scope FROM user_roles u JOIN role_permissions p ON p.role = u.role "
                "WHERE u.username = %s", (username,))
    return frozenset(tuple(r) for r in cur.fetchall())


def requires(obj, action):
    """Route decorator: the permission guard_api checks for any scope. requires(None, None) lets every signed-in user
    in. A route without it needs (*, *)."""
    def mark(view):
        view.permission = (obj, action)
        return view
    return mark


def can(obj, action, scope=None):
    return covers(g.grants, obj, action, scope)


def require(obj, action, scope=None):
    """Raise Denied unless the user may act on obj in scope, or in some scope when scope is None."""
    if not can(obj, action, scope):
        raise Denied("this needs %s %s%s" % (action, obj, "" if scope in (None, "*") else " in %s" % scope))


def denied(exc):
    return jsonify(error=str(exc)), 403


def as_list(grants):
    return [{"object": o, "action": a, "scope": s} for o, a, s in sorted(grants)]


def catalogue():
    return [{"object": o, "actions": list(a), "scope": s, "about": about} for o, (a, s, about) in OBJECTS.items()]

