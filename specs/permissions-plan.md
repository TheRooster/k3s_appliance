# Permissions plan, 2026-12-30

Replaces the 4 fixed roles of branch feature/roles with roles that admins define as rows: each role holds
permissions of the form (object, action, scope). Namespaces become an object of the appliance (option 2 of the
chat on 2026-12-30), and each app runs in exactly one of them.

## Decisions (the user, 2026-12-30)

- Objects and actions read, write and delete. Reboot and deploy count as write.
- A permission names one object or all of them: scope `*` or an object name. Pool and Namespace names first.
- One namespace per app, picked at creation. Several apps can share one. `default` is built in.
- The upgrade converts the Namespace manifests of existing apps into Namespace objects.
- The fixed roles work is folded in, not committed on its own.

## Objects

| Object | Scope | read | write | delete |
|---|---|---|---|---|
| Node | pool name | list, detail, suggest mounts | pre-config, assign pool, reboot | deprovision |
| AdminNode | none | list, detail | issue, confirm and clean up joins | remove |
| Pool | pool name | list | create, edit, set image | delete |
| Image | none | list | create, upload, finish | delete |
| Namespace | namespace | list | create | delete |
| App | namespace | list | create, order, deploy | delete the app |
| App.`<Kind>` | namespace | manifest text | save a manifest that holds the kind | delete a manifest that holds it |
| SSHKey | none | list | add | delete |
| User | none | list | add, set roles | delete |
| Role | none | list | create, edit | delete |
| Audit, Status, LoadBalancer | none | list | | |

Kinds: Deployment, StatefulSet, DaemonSet, Job, CronJob, Service, Ingress, ConfigMap, Secret, PersistentVolumeClaim,
PersistentVolume, ServiceAccount, Role, RoleBinding, ClusterRole, ClusterRoleBinding, and Other for every other kind.
A worker node without a pool has scope `""`, which only `*` covers. Every user changes their own password and signs
out without a permission.

## Rules

- A grant covers a request when its object is the object or `*`, its action is the action, and its scope is `*` or
  the scope of the request.
- Every `/api` route declares its permission with `@requires(object, action)`. guard_api refuses a request whose
  user holds that permission for no scope. A route then checks the scope of the object it touches. A route that
  declares nothing needs `*` (admin). A unit test lists every route.
- List routes return only the objects that the user may read: nodes by pool, pools, namespaces and apps by
  namespace.
- A user grants only what they hold: a role edit needs every permission it adds, and a role assignment needs every
  permission of the role. So User write or Role write alone does not give admin.
- Built-in role admin holds `(*, *, *)` and cannot be edited or deleted. An admin cannot delete themselves or take
  admin from themselves. python3 -m app.create_user adds admin.
- Seeded roles, editable: viewer (read everything), apps (read everything, write and delete App, Namespace and the
  namespaced kinds except Other), workers (read everything, write and delete Node, Pool, Image).

## Namespaces

- Table namespaces (name, builtin, created_by, created_at). Names follow the Kubernetes rule. `kube-*` and the
  namespaces of the appliance itself are refused. `default` is a built-in row that cannot be deleted.
- apps.namespace references it. The manifest rules set metadata.namespace on every object whose kind is not cluster
  scoped, refuse another value, and refuse kind Namespace.
- The join service creates the namespace before the dry run of a manifest of the app, so every object gets a server
  side dry run.
- Deleting an app leaves its namespace. Deleting a namespace needs no app in it, and queues delete_namespace, which
  deletes the cluster namespace and then the row.
- Upgrade: every Namespace object of a manifest becomes a row and leaves the manifest's content and applied text. A
  manifest with nothing left is deleted. Each app gets the namespace of its first object, else `default`. An app with
  objects in several namespaces also gets a message.

## Steps

1. Migration 0032: roles, role_permissions, user_roles, namespaces, apps.namespace, the seeded roles, the upgrade.
2. backend/app/permissions.py: the catalogue, the grant check, the escalation check. guard_api and `@requires`.
3. /api/roles, /api/users/<name>/roles, /api/me with the grants. Scoped checks and list filters in the routes.
4. Namespaces: /api/namespaces, the render rule, the join service create and delete.
5. UI: Roles panel with a grid on the Admin page, Namespaces panel and namespace choice on the Apps page, buttons and
   menu items hidden by permission.
6. Unit tests, the users VM test, docs/operations.md.

## Status (2026-12-30)

Steps 1 to 6 are built on feature/roles, uncommitted. 679 unit tests pass and lint is clean. On admin1 of the test
cluster, userstest.sh passed 56 checks and appstest.sh 133 checks, after an upgrade from 0031 that converted an app
with a Namespace manifest. The 4 LB tests (lbtest.sh, lbctltest.sh, lblistenertest.sh, lbviewtest.sh) are changed
for namespaces but not run yet: they need 2 admin nodes. The UI was checked through its API only.

## Left for later

- Finding 1: apps still apply as cluster-admin. A user who holds App.ClusterRoleBinding or App.Other can still escalate.
  Pod Security labels on the appliance namespaces now have an obvious place.
- Finding 2: Service externalIPs. Finding 3: the agent token.
