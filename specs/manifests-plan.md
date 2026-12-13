# Plan: manifests per node pool (roadmap feature 4)

## Decisions (2026-12-13)

- The appliance injects `nodeSelector: appliance/pool=<pool>` into every pod template of a pool manifest.
  The stored text stays as the operator typed it. A template that sets another value for that key, or sets
  `nodeName`, is refused.
- Deleting a manifest in the UI shows a checkbox "Also delete its objects from the cluster", off by default.
- A manifest belongs to one pool, or to no pool (cluster wide objects such as a Namespace).
- Privileged pods are refused: `privileged`, `hostNetwork`, `hostPID`, `hostIPC`, `hostPath` volumes and added
  capabilities other than a short allow list. Any admin UI user can write manifests, so the check keeps a
  manifest from taking over a node.

Assumptions: PyYAML is available on admin nodes (`python3-yaml` on Debian, `python3-pyyaml` on EL9, added to
the installer package lists). One file per manifest, named `appliance-manifest-<name>.yaml`, so the appliance never
touches files it did not write.

## Data and flow

Table `manifests`: `name` (DNS label, primary key), `pool` (null or FK to `node_pools`, restrict), `content`
(as typed), `applied` (rendered text that passed validation, null before the first pass), `state`
(`checking`, `valid`, `invalid`), `message`, `created_at`, `updated_at`, `created_by`.

1. `PUT /api/manifests/<name>` runs the local checks (size, YAML, kinds, placement, privileged settings),
   stores `content`, sets `state = checking` and queues a `check_manifest` operation.
2. The join service runs `kubectl apply --dry-run=server -f -` on the rendered text. On success it writes
   `applied` and `state = valid`. On failure it writes `state = invalid` and the kubectl message.
3. A new reconciler `manifest_sync` on every admin node writes `applied` to
   `/var/lib/rancher/k3s/server/manifests/appliance-manifest-<name>.yaml` and removes `appliance-*.yaml` files that have
   no row. k3s applies the files. It needs no kubectl rights.
4. `DELETE /api/manifests/<name>?objects=true` queues `delete_manifest`. With objects, the join service runs
   `kubectl delete --ignore-not-found -f -` on `applied`, then deletes the row. Without, it only deletes the row.
5. A pool with manifests cannot be deleted (409).

## Steps

1. Migration 0015, `backend/app/manifests.py` (checks, rendering, API), unit tests. Check: unit tests pass.
2. `check_manifest` and `delete_manifest` operations, the `node_ops` kind check, grants. Check: ops run on the VMs.
3. `manifest_sync` reconciler and installer role. Check: file appears on both admin nodes, removed with the row.
4. Admin page: manifests panel with pool select, editor, state pill, delete dialog. Dashboard: count per pool.
5. VM test `testenv/tests/manifeststest.sh`: pool manifest runs only on that pool's worker, invalid manifest is
   refused with a message, privileged pod refused, delete with and without objects.
6. Docs and roadmap status.
