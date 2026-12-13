# Node pools plan (roadmap feature 3)

Decisions of 2026-12-13, from the operator:

- When 2 or more pools match a new node, the pre-config screen preselects none. One match is preselected. No
  match preselects `kube`.
- Discovery reports the filesystem UUID of each disk. `fstab` entries use UUIDs only, never `sda` or `sdb`.
- Mount rules combine disk size and solid state. They suggest mountpoints from the pool template. The operator
  can override each suggestion.
- A pool or label change reaches workers that already joined, through a queued operation.

## Data

Migration 0014.

| Table | Change |
|---|---|
| `node_pools` | Add `os`, `labels` (object), `rules` (object), `mounts` (list). `kube` keeps empty rules, so it never matches |
| `worker_nodes` | Add `pool` (default `kube`, foreign key to `node_pools`) and `labels_applied` (object, the pool labels last set on the node) |
| `node_ops` | Kind `relabel_worker` joins the allowed kinds |

A pool name is one lowercase DNS label, because it prefixes hostnames. It does not change after creation.

## Pool fields

Rules must all hold (AND). A pool with no rules never matches by itself.

| Rule | Meaning |
|---|---|
| `arch` | `x86_64` or `aarch64` |
| `min_cpu_cores`, `min_memory_gib`, `min_disks` | Lower bounds |
| `mac_prefix` | Lowercase prefix of the node MAC |
| `vendor_contains` | Text in the MAC vendor name (IEEE registry) |
| `model_contains` | Text in the DMI vendor and product name, new in discovery |

Mount template entries: `mountpoint`, `fstype` (`ext4` or `xfs`), `min_size_gib`, `max_size_gib` and `ssd`
(true, false or unset). The suggestion walks the template in order and gives each entry the first unused disk
that fits.

Labels: at most 20 `key=value` pairs. A key may not use the domains `kubernetes.io`, `k8s.io` or `k3s.io`,
or the prefix `appliance/`, which the appliance sets (`appliance/node-id` and `appliance/pool`).

## Disk identity

Discovery reports per disk: name, size, `rotational`, filesystem `uuid`, `serial` and `wwn`. A disk is
identified by `uuid:...` when it holds a filesystem, else `serial:...` or `wwn:...`. A disk with none of them
cannot be mapped, and pre-config refuses it. Prepare it first (feature 7) or give the machine a disk serial.

Pre-config stores that identifier in each mount. The boot script finds the device from it, formats an empty
disk and writes `UUID=...` to `fstab`. A stored pre-config that names a device (`sda`) from before this feature
still runs.

## Steps

| # | Step | Check |
|---|---|---|
| 1 | Migration 0014 and pool validation (labels, rules, mounts) | Unit tests |
| 2 | Discovery reports disk fields and DMI, backend validates them | Unit tests, `discover.sh` run in a shell |
| 3 | Pool API: list, create, edit, delete. Delete is refused for `kube` and for a pool with nodes | Unit tests, VM test |
| 4 | Pool assignment in pre-config: `pool` field, `pool_matches` per node, mount suggestion, hostname from the pool | Unit tests, VM test |
| 5 | Boot script: pool labels, device lookup by identifier, UUID-only `fstab` | Unit tests with `BOOTSTRAP_DRY_RUN`, VM worker boot |
| 6 | `relabel_worker` operation: pool edit and pool move relabel joined workers | VM test |
| 7 | Bulk assignment: several waiting nodes get a pool, its OS, mounts and hostname in one request | VM test |
| 8 | Admin page: pools section, pool select with suggestions, bulk select. Dashboard shows nodes per pool | Page load, VM test |
| 9 | Docs and roadmap | Read |

Hostname rule for a pool change before the first join: a name of the form `<old pool>-<number>` is replaced by
the next name of the new pool. Any other name stays.
