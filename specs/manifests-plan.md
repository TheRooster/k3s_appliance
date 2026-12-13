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
(as typed), `applied` (rendered text that was applied last, null before the first apply), `state`
(`checking`, `applied`, `invalid`, `deleting`), `message`, `created_at`, `updated_at`, `created_by`.

1. `PUT /api/manifests/<name>` runs the local checks (size, YAML, kinds, placement, privileged settings),
   stores `content`, sets `state = checking` and queues an `apply_manifest` operation.
2. The join service runs `kubectl apply --dry-run=server -f -` on the rendered text, then `kubectl apply -f -`.
   On success it writes `applied` and `state = applied`. On failure it writes `state = invalid` and the kubectl
   message, and the last applied text stays.
3. `DELETE /api/manifests/<name>?objects=true` queues `delete_manifest`. With objects, the join service runs
   `kubectl delete --ignore-not-found -f -` on `applied`, then deletes the row. Without, it only deletes the row.
4. A pool with manifests cannot be deleted (409).

Refactor of 2026-12-13: the first version wrote the text to the k3s manifest directory (step 3 of the first
plan, a `manifest_sync` daemon on every admin node). k3s keeps an Addon record in `kube-system` for each file, and
it skips a file with a known checksum, so a manifest created again after its objects were deleted was not
applied. The appliance now applies with kubectl and keeps no file. Assumptions: the apply runs when a manifest is
saved, so a change made in the cluster by hand stays until the next save. An object that an edit removes from
the text stays in the cluster, because `kubectl apply` without a prune selector does not delete it.

## Steps

1. Migration 0015, `backend/app/manifests.py` (checks, rendering, API), unit tests. Check: unit tests pass.
2. `apply_manifest` and `delete_manifest` operations, the `node_ops` kind check, grants. Check: ops run on the VMs.
3. Done in the refactor: migration 0016 and kubectl apply replace the file writer.
4. Admin page: manifests panel with pool select, editor, state pill, delete dialog. Dashboard: count per pool.
5. VM test `testenv/tests/manifeststest.sh`: pool manifest runs only on that pool's worker, invalid manifest is
   refused with a message, privileged pod refused, delete with and without objects.
6. Docs and roadmap status.
