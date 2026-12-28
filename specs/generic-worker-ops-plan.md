# Generic worker operations: refactor plan

**Effort (estimate):** 9 to 13 working days.
**What you gain:** every configured node boots the image of its pool, and the default pool starts on built-in Alpine. One operation library serves every image. The node picks its init system adapter at boot, so a new init system needs one adapter file and no backend change.
**What you pay:** a migration that drops the OS field, a larger built-in Alpine boot (tools installed by Alpine's init), and a rework of discovery and the iPXE route.

## Why
Step 7 of `worker-images-plan.md` added a branch: a pool with an image gets `systemd_ops.py`, and a pool without one gets `alpine_ops.py`. "No image" means Alpine in 6 places. Alpine, as a distribution, is mixed into code that should depend only on the init system, the tools in the image, or the image's own settings.

## Findings
Each item is a place where the code branches on "Alpine or not", or hard codes one distribution.

| # | Where | Special case |
|---|---|---|
| 1 | `backend/app/bootstrap.py:53` `script_os` | An image pool gets `systemd`. Every other node gets its pre-config `os`. |
| 2 | `backend/app/bootstrap.py:24` `PACKAGES` | Alpine nodes install curl and iptables at boot. Image nodes install nothing. |
| 3 | `backend/app/ipxe.py:34-49` and `:86-127` | Two boot builders: `boot_script` reads `alpine/manifest.json`, `image_script` reads `worker_images`. A NULL pool image selects Alpine. |
| 4 | `backend/app/ipxe.py:26` `ALPINE_ARCH` | The architecture map carries Alpine's name, and the console errors name Alpine. |
| 5 | `backend/app/pools.py:300-328`, `migrations/versions/0023` (0021 before the merge of ui_overhaul) | `image_id` NULL means "built-in Alpine", and assign accepts null. |
| 6 | `backend/app/validate.py:13`, `pools.py:122`, `nodes.py:88`, `admin.html:42,62`, `admin.js:154,360,378` | An OS field on pools and pre-configs with one choice, `alpine`. Since step 3 it decides nothing for image pools. |
| 7 | `templates/bootstrap/alpine_ops.py` | One file mixes 4 concerns: OpenRC (`rc-service`), apk (`install_package`), mdev (`_settle_devices`) and ifupdown (`configure_network`). |
| 8 | `templates/bootstrap/systemd_ops.py:33` | `set_hostname` overrides the common one, because Arch has no `hostname` command. |
| 9 | `alpine_ops.py:49`, `systemd_ops.py:72` | Two `join_k3s` copies of about 60 lines. Only the service commands and the log source differ. tmpfs, SELinux labels and the installer settings sit in the systemd copy only. |
| 10 | `templates/bootstrap/alpine.j2`, `systemd.j2`, `roles/bootstrap_scripts` | 2 templates that differ by one package loop, stored as 2 `config_templates` rows. |
| 11 | `templates/worker/k8s-appliance.start`, `worker-images/hook/k8s-appliance-hook` | 2 hooks do the same job. The Alpine hook uses wget and `apk add python3`. The image hook uses curl. |
| 12 | `backend/app/nodes.py:323` | Reboot works only for nodes in `pre_config` status, because only discovery runs the listener. An active node has no reboot action. |
| 13 | `backend/app/ipxe.py:113-119` | Discovery boots the Alpine files from `alpine/manifest.json`. After R3 that manifest is gone, so discovery must name its image another way. |
| 14 | `roles/worker_boot` `alpine_kernel_args` | One kernel argument line for every architecture. The test install needed `console=ttyS0 console=ttyAMA0` to see an x86_64 boot. |

Kept as it is: discovery runs on built-in Alpine (decision 3). It is a separate flow with its own script, which needs `apk add` and busybox `nc -e` (`templates/worker/discover.sh:147,150,194`), so it is not a branch of the configured boot.

Out of scope: the admin installer branches on `os_family` in 10 places for Debian and Rocky admin hosts. Those branches choose package names for the admin host, which is the normal Ansible pattern. The same-release check in `admin_join.py:274` is a rule for admin nodes.

## Target design
- All configured nodes have a pool. A node without a pre-config is in discovery, a separate flow on built-in Alpine.
- Every pool has an image (`node_pools.image_id NOT NULL`). The installer registers built-in Alpine as an ordinary `worker_images` row and assigns it to the default pool on a new install. An operator can assign any ready image to any pool, the default pool included.
- One iPXE builder: an image, then its files and kernel arguments for the node's architecture. A configured node gets its pool's image and a bootstrap URL. A node in discovery gets the newest built-in Alpine version and the `discover.sh` URL.
- An image version lists its files by role per architecture. `kernel` and `initrd` are required. Other roles (`root`, `modloop`, `apkovl`) are free names. Kernel arguments use `{url:<role>}` and `{base_url}` and can be set per architecture.
- One operation library. `common_ops.py` holds every operation, `join_k3s` included. Each init file (`systemd_ops.py`, and `openrc_ops.py`, renamed from `alpine_ops.py`) holds only a service adapter: `detect`, `start`, `restart`, `state` and `logs`. The backend sends common plus every adapter. The node picks the adapter whose `detect` matches PID 1. With no match, the script stops with a message that names PID 1.
- Tool differences are detected at run time: `udevadm settle` when udevadm exists, else `mdev -s`. The hostname is written to `/proc/sys/kernel/hostname`. Modules are waited for whatever the image. SELinux labels are applied when `/sys/fs/selinux/enforce` exists. The tmpfs data directory applies to every diskless root.
- No node installs packages at boot. Built-in Alpine meets the image contract: its apkovl lists the contract's packages in `/etc/apk/world`, so Alpine's own init installs them from `alpine_repo` before the hook runs. `install_package` becomes a check that names a missing tool.
- One hook script (POSIX sh, curl or wget) with one small service wrapper per init: a systemd unit and an OpenRC `local.d` file.
- One template, `bootstrap.j2`, stored as `('bootstrap-script', 'default')`.

## Decisions
1. **Tools on built-in Alpine (decided 2026-12-27).** Alpine installs the contract's packages at boot through `/etc/apk/world`. The cost is about 40 to 60 MB more RAM and a slower boot, to be measured in R1. Today's rule that mdadm and lvm2 come only when a member exists (about 10 MiB) goes.
2. **Alpine upgrades by the installer (decided 2026-12-27).** A new Alpine release becomes a new version. The installer moves the default pool to it only when that pool is on the previous installer version. A pool that an operator set stays where it is.
3. **Discovery image (decided 2026-12-27).** Discovery stays on built-in Alpine. It is a separate flow, and `discover.sh` keeps its Alpine tools.
4. **Reboot of an active node (decided 2026-12-27).** A drain and an `nsenter reboot` job, like the poweroff job of deprovision, because that path works on every init. The listener stays for nodes in discovery.

## Steps
1. **R1: built-in Alpine meets the contract, 1 to 2 days.** `apkovl.py` writes `/etc/apk/world` with the contract's packages, a DHCP `/etc/network/interfaces` and the hostname file. The hook stops calling `apk add`. Verify: an Alpine worker discovers and joins, with RAM and boot time recorded against today.
2. **R2: one operation library with init adapters, 2 to 3 days.** Move `join_k3s`, hostname, device settle, module wait, SELinux and tmpfs into `common_ops.py`. Rename `alpine_ops.py` to `openrc_ops.py`. Each init file then holds only the service adapter. Remove `configure_network`, `PACKAGES`, `script_os`, `systemd.j2` and `alpine.j2`, and add `bootstrap.j2`. Verify: unit tests for adapter detection and the unknown-init error. Then `imagejointest.sh` passes on Debian, Rocky and Arch, and an Alpine worker joins.
3. **R3: built-in Alpine as an image row, 3 to 4 days.** Free file roles and per-architecture kernel arguments in `worker_images`, the upload API and `check-image.sh`. The installer writes the Alpine files under `images/alpine/<version>/<arch>/`, registers the row, and assigns the default pool on a new install. A migration registers Alpine on existing installs, sets every pool to it, and makes `image_id NOT NULL`. `ipxe.py` keeps one builder. Discovery boots the newest built-in Alpine version. `manifest.json`, `boot_script` and `/ipxe/alpine` go. Verify: the Alpine kernel line holds the same arguments as before (order may change), and `ipxetest.sh`, `discotest.sh`, `arm64test.sh` and `imagejointest.sh` pass.
4. **R4: drop the OS field, 1 day.** A migration drops `node_pools.os` and removes `os` from `pre_config`. Remove `OS_CHOICES` and the OS selects. The pool form shows the pool's image, which plan step 8 then extends. Verify: `poolstest.sh`, `preconfigtest.sh` and the unit tests.
5. **R5: reboot for every configured node, 1 to 2 days (decision 4).** Add the drain and reboot job for active nodes. Verify: an active Debian node and an active Alpine node reboot from the API and rejoin.
6. **R6: one hook, 1 day.** One hook script (POSIX sh, curl or wget), the systemd unit and the OpenRC `local.d` wrapper. The apkovl and the image hook bundle ship the same file, so discovery uses it too. Verify: discovery and a join on Alpine and Debian.

## R1 results (2026-12-27)
`imagejointest.sh` with `IMG=builtin` passed on one admin node, an arm64 worker with 4 GB and one disk, before and after R1.

| Measure | Before R1 | After R1 |
|---|---|---|
| Ready after the pre-config reboot | 102 s | 61 s |
| Back after a reset | 73 s | 52 s |
| Memory available after the join | 3247 MB | 3251 MB |

- The initramfs installs the 8 packages of `alpine_world_packages` in about 10 s at every boot, and the bootstrap then installs nothing.
- The memory cost is 0. The bootstrap installed the same tools before, except mdadm and lvm2 on nodes without volumes.
- The hook writes `/etc/network/interfaces` for the interface of the default route and starts `networking`, so a udhcpc keeps the lease on discovery nodes too. The apkovl cannot hold that file, because the interface name is known only at boot. No hostname file either: the bootstrap sets the name per node.
- `configure_network` in `alpine_ops.py` and `PACKAGES` in `bootstrap.py` now change nothing on Alpine. R2 removes them.

## R2 results (2026-12-27)
`imagejointest.sh` passed with one library for every node on one admin node, a 4 GB worker and one disk.

| Image | Ready | Back after a reset | Memory available |
|---|---|---|---|
| Built-in Alpine (arm64, OpenRC) | 62 s | 52 s | 3263 MB |
| Debian 13 (arm64, systemd) | 82 s | 72 s | 3114 MB |
| Rocky 9 (arm64, systemd), SELinux enforcing, 0 denials | 92 s | 62 s | 3097 MB |
| Arch (x86_64 emulated, systemd) | 92 s | 82 s | 2498 MB |

- The backend stores one template, `('bootstrap-script', 'default')`, and sends `common_ops.py` with every `*_ops.py` adapter. The installer deletes the `alpine` and `systemd` rows and any `*_ops.py` that left the repository.
- `openrc_ops.py` and `systemd_ops.py` hold one adapter class each: detect, start, restart, state, logs and report. `join_k3s`, the hostname, the network wait, device settle, the module wait, SELinux labels and the tmpfs data directory are in `common_ops.py`.
- `install_package` became `require_tool(command, package)`, which names the missing package and installs nothing.
- Alpine now also gets its own tmpfs on `/var/lib/rancher`, like the image nodes. Its root was already tmpfs, so only the mount differs.
- The install of `INSTALL_K3S_SKIP_START=true` and an adapter start now runs on Alpine too. The k3s installer still writes the OpenRC service.

## R3 results (2026-12-27)
`imagejointest.sh` (built-in Alpine and Debian 13) and `uploadtest.sh` (43 checks) passed on one admin node and a 4 GB arm64 worker.

| Image | Ready | Back after a reset | Memory available |
|---|---|---|---|
| Built-in Alpine (arm64) | 82 s | 52 s | 3258 MB |
| Debian 13 (arm64) | 62 s | 62 s | 3115 MB |

- Each arch entry of `worker_images.arches` holds `files` (role to file name), `size`, `sha256` and its own `kernel_args`. Roles are free names, with `kernel` and `initrd` required and 8 roles at most. Migration 0025 converts existing rows.
- The placeholders are `{url:<role>}` and `{base_url}`. `{root_url}` became `{url:root}` in the recipes and in stored rows. The kernel line is the fixed arguments, then the image's, then the arch's.
- `register_alpine.py` runs on every admin node after the apkovl build. It hard links the Alpine files under `images/alpine/<version>/<arch>/` and adds a version only when a sum or the kernel arguments change. 3 install runs left 1 version and 1 `image_register` audit row.
- A new version moves the default pool only from an earlier installer version (decision 2). Every pool without an image gets the newest one.
- `ipxe.py` has one builder for every boot. A configured node boots its pool's image. Discovery boots the newest ready installer version of `alpine`, and the API refuses to delete that version.
- A new pool starts on the default pool's image, and `PUT /api/pools/<name>/image` refuses null.
- Deviations from step 3:
  - `node_pools.image_id` stays nullable. The migrations run before `worker_boot` downloads Alpine, so no migration can register it. The installer and the API leave no pool without an image.
  - `/srv/ipxe/alpine/` stays as the download cache, because peer admin nodes download Alpine from the controller's `/ipxe/alpine/<arch>/`. `manifest.json` and `boot_script` are gone.
  - `check-image.sh` is unchanged. It checks the root tree of a recipe, and roles are a property of the upload.
- `ipxetest.sh`, `discotest.sh`, `arm64test.sh`, `jointest.sh` and `ltstest.sh` need 4 admin nodes and did not run. `arm64test.sh`, `jointest.sh` and `ltstest.sh` now read the image directory in place of `manifest.json`.

## R4 and R5 results (2026-12-27)
`imagejointest.sh` with `IMG=builtin` passed with both steps on one admin node and a 4 GB arm64 worker.

- R4: migration 0026 drops `node_pools.os` and removes the `os` key from every `pre_config`. The API ignores an `os` field that older clients send. `OS_CHOICES` and both OS selects are gone. Pool rows carry `image` (id, name, version), and the pool table and form show it.
- R4: a pre-config without mounts is `{"mounts": []}`. `hostname_of` and the bootstrap now test `pre_config is None`, so an empty object still counts as configured.
- R4: the first VM run found a 500 on `GET /api/pools`. The image subquery returned a second column called `name`, so `ORDER BY name` was ambiguous. The image columns now have aliases.
- R5: `POST /api/nodes/<id>/reboot` on an active node queues `reboot_worker` (migration 0027) and returns 202. A pre_config node keeps the listener. A lost node gets 409.
- R5: the join service drains the node, runs the reboot host job (`host_job`, shared with poweroff), waits up to `REBOOT_WAIT` (900 s) for Ready with a new boot ID, then uncordons. A node that does not come back stays cordoned and the operation fails.
- R5: the API reboot of the Alpine node took 62 s, and a second request while it ran got 409. The node came back uncordoned with its disk mounted.
- R5 on Debian 13: the API reboot took 51 s, and the node came back Ready in 52 s and uncordoned.

## R6 results (2026-12-27)
`imagejointest.sh` passed on built-in Alpine and on Debian 13 with one admin node and a 4 GB arm64 worker.

- `worker-images/hook/k8s-appliance-hook` is the one hook: POSIX sh, curl or wget, the script in `/run`. systemd starts it with `k8s-appliance.service`. OpenRC starts it with `k8s-appliance.start`, which moved from `templates/worker/`.
- The OpenRC wrapper keeps the Alpine network setup of R1 (udhcpc, `/etc/network/interfaces`, `networking`), the log file and the console output.
- The apkovl holds both files. The hook served on the admin node has the same sha256 as the repository copy.
- `check-image.sh` reports `hook-enabled` for an enabled systemd unit or for the OpenRC wrapper with `local` in the default runlevel.
- `install.sh` and `stage_repo.yml` now copy `worker-images/hook` to `/opt/k8s-appliance/repo`. The first R6 run failed at the apkovl build without it.
- The new apkovl changed a sum, so the installer registered Alpine version 2 and moved the default pool to it from version 1 (decision 2).
- Discovery took 31 s, Ready after pre-config 61 s, back after a reset 52 s, the API reboot 51 s.
- The Debian 13 image on disk was built before R6, so it still runs the old hook. A rebuild in Docker with the VMs stopped puts the new hook in it.

## Order with the worker images plan
Do R1 to R4 before plan step 6 (replication) and step 8 (UI). Replication then copies built-in Alpine like any other image. The UI is then built once, with no OS select. R5 and R6 can follow step 6.

## Risks
- R3 changes the boot of every existing node in one release. The migration and the installer must ship together, and `ipxetest.sh` must pass on an upgraded install as well as on a new one.
- Alpine installs packages from `alpine_repo` at every boot (R1). A node that cannot reach the mirror boots without its tools. That dependency exists today for `apk add python3`, so it does not grow.
- Detecting the init at run time trusts PID 1. A container-style image with a shell as PID 1 matches no adapter and stops with the message, which is the intended result.
