# Support operator-supplied worker images

**Effort (estimate):** 21 to 32 working days. Arch adds about 2 to 3 of them.
**What you gain:** any systemd distro that meets the image contract works with no new code here, and operators own image rebuilds and security fixes.
**What you pay:** upload, storage, replication between admin nodes, and support for images we did not build.

## What changes from the first plan
- Removed: the image build pipeline, GitHub release hosting, the `WORKER_OSES` installer input, and one operation library per distro.
- Added: a written image contract, a hook bundle with a check script, upload, and replication to every admin node.
- Unchanged: the prototype, the library split, the boot path work, and Alpine for discovery. Built-in Alpine stays the default.

## The image contract
- Files per architecture: kernel, initramfs and squashfs root, plus a kernel argument line with a placeholder for the root image URL.
- The initramfs must fetch the root over HTTP into RAM (`live-boot` on Debian, dracut `livenet` on Rocky, `mkinitcpio-archiso` on Arch). The contract allows a base URL as well as a file URL, because the Arch hook expects its own directory layout.
- The root needs systemd, DHCP, python3, curl, iptables, filesystem tools, LVM and mdadm. SELinux images also need `k3s-selinux`.
- The operator installs our hook bundle: one script and one systemd unit that fetch and run the bootstrap script.
- Workers install no packages at boot, so one `systemd_ops.py` can serve every distro.

## Decisions made
- Upload is through the admin page, with the same API usable from `curl`.
- Every upload is a new, unchangeable version. An administrator assigns one version to a node pool, and members get it at their next boot. Assignment reboots nothing.
- The pool alone decides the image, so the OS field leaves the per-node pre-config form. Existing pools and nodes stay on built-in Alpine.
- Rollback means assigning the earlier version to the pool. To try a version, put one node in a test pool.
- Example recipes cover Debian 13, Rocky 9 and Arch. Image files live on the disk of each admin node.

## Steps
1. **Prototype, 4 to 5 days.** Build Debian, Rocky and Arch images by hand to the contract, boot each over iPXE, and join k3s. Verify: all three nodes Ready, with RAM use recorded. **Stop here for your review.**
2. **Split the operation library, 2 to 3 days.** Move disk, fstab and report code to `common_ops.py`. Verify: unit tests pass and an Alpine worker still joins.
3. **Make the boot path image-aware, 2 to 3 days.** `/ipxe/node` picks files and arguments from the version assigned to the node's pool, and discovery stays on Alpine. Verify: Alpine output stays byte-identical, and a missing image prints a clear console error.
4. **Contract, hook bundle and recipes, 3 to 4 days.** Add `check-image.sh`, which operators run inside the root before packing it. Pin Arch to a dated package snapshot, because it has no releases. Verify: all three recipes pass, and an image without python3 fails with its name.
5. **Upload and storage, 3 to 4 days.** Store image files on the disk of each admin node, served by the internal nginx (decided). Add a `worker_images` table for names, versions, sums and kernel arguments only, and an API for upload, assign and delete. Upload in chunks, because the backend accepts only 64 KB per request today. Check sha256, file type and free disk space. Verify: a broken upload can never be assigned.
6. **Replication, 2 to 3 days.** Add a service on each admin node that pulls missing files from a peer and checks sha256. A version can be assigned only when every live admin node has its files. Verify: a failover and a newly joined admin node both serve the image.
7. **systemd operations, 2 to 4 days.** Write `systemd_ops.py`: services, `udevadm settle`, journald logs, and the `native` snapshotter on an `overlay` root. Verify: join, mounts, reboot and deprovision pass on all three images, with SELinux enforcing on Rocky.
8. **UI, 1 to 2 days.** Add an images panel and an image version list on the pool form. Show which nodes still run an older version and need a reboot. Refuse deletion while a pool uses the version. Verify: unit tests, and you check the page in a browser.
9. **Full test and docs, 2 to 4 days.** Add `imagetest.sh`: upload, assign to a pool, reboot a member, roll back and fail over. Write the operator guide.

## Step 1 results (2026-12-14)
Each image booted over iPXE on a 4 GB diskless VM, joined k3s v1.37.3 as Ready, and ran a pod that reached DNS, the k3s API and the internet. Debian and Rocky ran on arm64 at native speed, Arch on emulated x86_64. Debian and Rocky on x86_64, and physical hardware, are not tested.
- Debian 13: root image 175 MB, joined 26 s after kernel start, 3.1 GB RAM free after the join, 2.0 GB writable space.
- Rocky 9: root image 129 MB, 37 s (25 s on the run before), 3.1 GB free, 781 MB writable space, SELinux enforcing with 0 denials.
- Arch: root image 335 MB, 71 s, 2.5 GB free, 2.0 GB writable space. Its boot hook keeps the root image in RAM twice.

What the steps must include:
- Step 3: the appliance adds `BOOTIF` with the MAC that iPXE used. Arch also needs `net.ifnames=0`, or DHCP fails when udev renames the interface.
- Step 4: the recipes list their kernel arguments, with `cow_spacesize=50%` for Arch. Its 256 MB default is too small for k3s.
- Step 7: give `/var/lib/rancher` its own tmpfs when no disk is mounted there, because the writable space differs per distro and Rocky's 781 MB holds few container images.
- Step 7: install k3s with `INSTALL_K3S_SKIP_SELINUX_RPM=true`, then label the k3s binary before the agent starts. The k3s installer otherwise calls `yum`, which the image lacks.
- Step 7: set the hostname without the `hostname` command, which Arch lacks.
- The DHCP address stayed the same from iPXE to the booted OS on all three, so the token lease check holds.

## Step 4 results (2026-12-27)
All three recipes built in Docker Desktop (3 GB) on an arm64 Mac and passed `check-image.sh` with nothing missing.
- Debian 13 arm64: root 167 MB, initrd 41 MB, kernel 36 MB, 14 checks.
- Rocky 9 arm64: root 129 MB, initrd 52 MB, kernel 13 MB, 15 checks with `k3s-selinux`.
- Arch x86_64 (emulated, 17 minutes): root 320 MB, initrd 56 MB, kernel 17 MB, 14 checks. The first try failed when a download from archive.archlinux.org stalled for 10 s. A retry passed.
- A Debian root with `/usr/bin/python3*` deleted printed `MISSING python3` and exited 1.
- `mksquashfs` skips POSIX ACL xattrs on Debian and Arch with a warning. The Debian image booted without trouble.
- The Arch recipe installs no `linux-firmware`, so mkinitcpio warns for modules such as `bnx2`. Physical NICs that need firmware will probably fail.

Boot test of steps 3 and 4 (2026-12-26), one admin node and one arm64 worker: a pool assigned the Debian image, iPXE loaded its kernel and initrd, live-boot fetched the root over HTTP, and the hook fetched the bootstrap script. The Alpine bootstrap then failed at `configure_network`, because `/etc/network/interfaces` does not exist on Debian. Step 7 replaces that code.

## Step 5 results (2026-12-27)
`testenv/tests/uploadtest.sh` passed 41 checks on one Debian 12 admin node. It uploaded the 254 MB Debian image in 8 MB chunks, and the internal nginx served all 3 files with matching sums.
- A declared sum that does not match fails finish with 422, the version stays uploading, and assign gives 409.
- Unfinished versions cannot be assigned, and nginx returns 404 for `images/.staging/`.
- Delete gives 409 while a pool uses the version. Every action writes an `audit_log` row with the user.
- Debian 12 ships Flask 2.2.2 and Werkzeug 2.2.2. There `MAX_CONTENT_LENGTH` does not limit JSON bodies, and `request.max_content_length` cannot be set. The external nginx now caps every route at 64 KB, and the chunk route reads the WSGI input directly.
- Open: deleting the newest version lets the next upload reuse its number. Finish hashes every file while it holds the single gunicorn worker, which has a 30 s timeout.

## Step 6 results (2026-12-28)
`testenv/tests/imagesynctest.sh` passed on admin1 and a newly joined admin2 (3 GB), with the Debian 13 arm64 image (254 MB).

- `reconciler/image_sync.py` runs as `k8s-image-sync` on every admin node, as the backend user, with the backend's database account. A pass runs at start, on NOTIFY `worker_images` and every 60 s.
- Migration 0028 adds `image_copies` (version and admin node with all files checked) and `image_hosts` (node and the time of its last pass). A finish writes the copy row of its node.
- A version without a copy row for this node is checked here first. Missing or wrong files come from the internal nginx of a node with a copy, through `.staging`, with size and sha256 checked, then go into place with mode 644.
- A version directory that no row names goes after 1 hour, so a finish or an Alpine registration that is not committed yet keeps its files. Unit tests cover this. The VM test did not wait the hour.
- A pool gets a version only when every node with a pass in the last 180 s has a copy. The 409 lists the nodes that lack it. A node that is down does not block an assign, and its sync pulls the version when it is back.
- Results:
  - admin2 pulled the Debian image 41 s after its join, and built-in Alpine was there from its own install. The sums matched, with mode 644 and an empty staging folder.
  - With the sync of admin2 stopped and its copy row removed, the assign got 409 naming admin2. After a restart, admin2 checked its files in 10 s and the assign passed.
  - With admin1 powered off, admin2 held the external VIP and served the files at 10.10.0.3. The delete after admin1 came back removed the copy rows.
- The internal VIP follows the Patroni primary, and 2 nodes without quorum cannot move it. A worker still boots from admin2, because each node's Kea and `boot.ipxe` give that node's own address. The first test run expected the internal VIP on admin2 and failed there. The test now checks admin2's own address.
- Not covered: a node that joins while another is down, and the 1-hour removal on the VM.

## Step 7 results (2026-12-27)
`testenv/tests/imagejointest.sh` passed on one admin node with each image. It uploads the image, assigns it to a pool, and boots a 4 GB worker with one blank disk. Then it checks the join, an ext4 mount at `/data`, a reboot and the deprovision.
- Debian 13 arm64: Ready 154 s after the pre-config reboot, back 124 s after a reset.
- Rocky 9 arm64: Ready in 123 s, back in 93 s, SELinux enforcing with 0 denials in the kernel log.
- Arch x86_64 (emulated): Ready in 164 s, back in 92 s.
- On all three, `/var/lib/rancher` was its own tmpfs with the `native` snapshotter, and the disk was formatted once and kept across the reboot.
- A node in a pool with an image gets `systemd_ops.py` and the `systemd` template, whatever its pre-config OS says.
- `systemctl is-active` reports a starting agent as activating. The first version restarted it then, so the restart now waits for failed or inactive.
- `testenv.sh` gave the arm64 worker no `WORKER_DISK` disks. It does now.
- The x86_64 Alpine discovery boot printed nothing with `ALPINE_KERNEL_ARGS=console=ttyAMA0`, and it did not report within 15 minutes. With `console=ttyS0 console=ttyAMA0` it reported in 61 s. The cause is not known.
- Not run: an Alpine worker join after the move of the k3s module list to `common_ops.py`. The unit tests pass.

## Step 8 results (2026-12-28)

- `main` was fast-forwarded to `ui_overhaul` (26609f3) and merged into this branch (7d9cbb8). The UI is on `pools.html` and `nodes.html`, so step 8 adds a page and does not extend `admin.html`.
- New page `/ui/images/` (`images.html`, `images.js`) has one tab per image name. The chosen tab lists its versions newest first, each with its state, upload progress, roles and size per architecture, kernel arguments, copies per admin node, pools and workers.
- The upload form picks the image from a list of the existing names, set to the open tab. Its last entry, "New image", shows a name field, so a typo cannot start a new image by mistake.
- Upload on the page computes each sha256 in the browser, sends 8 MB chunks, and calls finish. A chunk the server already has gets a 409 with its offset, and the upload goes on from there.
- Delete is disabled, with a tooltip, while a pool uses the version or discovery boots it. The API refuses both too.
- The pool form has an image select of the ready versions. A save calls `PUT /api/pools/<name>/image` when the version changes. A refusal names the admin nodes that lack the version and keeps the form open.
- Migration 0029 adds `worker_nodes.boot_image_id`. `/ipxe/node` sets it when it gives a configured node its boot. `GET /api/nodes` gives `needs_reboot` for an active node whose pool has another version, and `GET /api/pools` counts those nodes.
- The pool row says how many nodes run an older version. A node card says "Runs an older image of pool X. Reboot to update."
- `GET /api/images` adds `copies`, `nodes`, the live `hosts` and `discovery_id`.
- Admin nodes report their hardware. Migration 0030 adds `admin_nodes.hw_facts` and `hw_checked_at`. Each pass of `k8s-node-sync` reads `/proc`, `/sys` and `lsblk` in the format of a worker's discovery post, plus each device's mountpoint and the OS name, and writes them. The admin API runs them through `inventory.parse_discovery`, so GPUs get names and bad facts show as none. A Rocky 9 container gave real facts, mountpoints included.
- One card function, `nodeCardOf()` in `common.js`, draws workers and admin nodes: name link, state pill, a line under the name, MAC, Model, CPU, Arch, Memory, GPU, Image or OS, Storage, and "Seen". An admin node's pill comes from its service reports: Healthy, N problems or No report. On the dashboard the service lights take the place of the hardware rows. The nodes page adds the buttons. The admin node page has the same hardware column, disk table and GPU table as a worker.
- The nodes page has 3 tabs: Waiting (with its count), Worker nodes and Admin nodes. The URL fragment (`#waiting`, `#workers`, `#admins`) picks the tab. The SSH keys panel moved to a new Admin page, `/ui/admin/`, which replaces the redirect from that URL to the nodes page.
- Every worker card has an Image row: the version the node booted, else its pool's version, else "built-in Alpine (discovery)" while it waits. The node name links to a new page `/ui/node/?id=<node_id>`, and that link covers the whole card. Buttons, inputs and the SSH line sit above the link.
- The node page shows status, software (running image, pool image, pool labels), hardware, every disk, partition and volume with its identifiers and mount, GPUs, and the last 20 operations. Its data comes from the new route `GET /api/nodes/<node>`. Its head has the same buttons as the card: Reboot, Set up or Edit, and Deprovision. `workerButtons()` in `common.js` makes them for both, and Reboot and Deprovision are disabled while an operation on the node is queued or running. The pre-config form code moved from `nodes.js` to `preconfig.js`, which both pages load. Logs and events are left for later.
- Admin node cards on the nodes page and the dashboard link to the same page as `/ui/node/?admin=<node_id>`. It shows the service lights and problems from `GET /api/status`, the node's details, and its removals, from the new route `GET /api/admin-nodes/<node>`. Its buttons are Remove and Remove dead node, made by `adminButtons()` for the card and the page. The status helpers moved from `dashboard.js` to `common.js`, and the removal and reboot actions from `nodes.js` to `common.js`.
- Tests: `make test` 565 passed, 1 skipped. Chrome check on the demo UI (`devui.py` with Postgres 16 in Docker, as no Postgres runs on this Mac): the 3 pages render with no console errors, a 9 MB upload went through the form in 2 chunks, an assign to a version admin3 lacked was refused, and the allowed assign marked 2 storage nodes for a reboot.
- `devui.py` seeds 6 image versions, copies, pools on images and booted versions, and sets `IPXE_ROOT` to its state folder so uploads work.
- The pool form saves labels, rules and mounts first. When the image assign is then refused, those 3 are saved already.

## Step 9 results (2026-12-28)

- `testenv/tests/imagetest.sh` passed on 3 admin nodes after a clean install of admin1 and joins of admin2 and admin3. The image was a new Debian 13 arm64 build of the current recipe.
- 2 versions of one image, tagged `imagetest=1` and `imagetest=2` in the kernel arguments. Both reached every admin node within 10 s of the finish.
- Version 1 assigned, worker discovered in 41 s and Ready 72 s after the pre-config reboot. `boot_image_id` and `/proc/cmdline` both named version 1.
- Version 2 assigned: the node and the pool reported 1 node to reboot, and deleting version 2 was refused (409). The API reboot (drain, job, uncordon) took 62 s, then the node ran version 2.
- Rollback to version 1 and a second API reboot: version 1 again, in 62 s.
- Failover: admin1 held the internal VIP and was powered off. The VIP moved, the database and backend answered, and a power cycled worker booted version 1 from admin2 (`http://10.10.0.3`) in 63 s. admin1 came back as a member of etcd, Patroni and k3s.
- Clean up: deprovision, delete both versions and the pool.
- The admin hardware reader of `k8s-node-sync` reported arch, cores, memory, OS, 4 devices with mountpoints and the MAC on all 3 VM admin nodes, with no warnings.
- The first run failed silently: a JSON body with a comma inside `"$(...)"` was brace-expanded by macOS bash 3.2, so the pre-config got 400 while `check` passed. The body now sits in a variable. `specs/test-suite-plan.md` adds `set +B` to `lib.sh` for every script.
- The operator guide is `docs/worker-images.md`. `docs/operations.md`, `docs/install.md` and `worker-images/README.md` link to it and use the new page and tab names.

## Risks
- Trust: an uploaded image runs as root on workers and receives the k3s join token. Upload needs an admin login, an audit record, and validated kernel arguments, because a newline could add iPXE commands.
- Support: a bad image fails before our hook runs, so the admin page sees only silence. Show "image sent, no report" after a timeout.
- Arch: official packages are x86_64 only, so the recipe has no arm64 build. Its newer kernels may break k3s networking sooner than Debian or Rocky.
- Mixed pools: a version may lack files for a member's architecture. The pool form warns, and the node prints a console error at boot.
- Unplanned reboots: a power loss after assignment also moves a node to the new version.
- Disk: versions multiply by architecture and by admin node. The images panel shows disk use, and operators delete unassigned versions.
- Lease check, boot load on the internal nginx, and the missing test VMs with 17 GB free remain from the first plan.

## Build host (decided 2026-12-26)
- Recipes build locally in Docker Desktop, capped at 3 GB (`MemoryMiB` 3072), one build at a time, with the test VMs stopped.
- Possible later: GitHub Actions. The repo is public, so standard runners cost nothing. `ubuntu-latest` builds x86_64 natively, including Arch, and `ubuntu-24.04-arm` builds arm64.
