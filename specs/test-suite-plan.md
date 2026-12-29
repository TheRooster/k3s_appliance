# VM test suite: refactor plan

**Effort (estimate):** 10 to 15 working days.
**When:** on `main`, after `feature/worker-images` is merged. Drafted 2026-12-28.
**What you gain:** one command runs every VM test in a fixed order, from clean disks, on an arm64 Mac or an x86_64
Linux host. Each stage deploys once and boots at most one worker, so a full run probably takes hours where the
scripts one by one take days. A test that needs a foreign architecture runs under emulation only when asked, and every skip shows in
the summary.
**What you pay:** a host layer in `testenv.sh` for Linux (KVM, a bridge for the external network), shared helpers in
`lib.sh`, and edits to most of the 48 scripts.

## Findings (2026-12-28)

| # | Finding |
|---|---|
| 1 | No runner covers the suite. `fulltest.sh` chains 4 of 48 scripts. |
| 2 | 45 scripts copy the repo and re-run `install.sh` on their own, about 5 min each, mostly on an unchanged cluster. |
| 3 | 17 scripts boot a worker. An x86_64 worker runs under TCG on the Mac and takes 3 to 25 min per boot. An arm64 worker runs on HVF and takes about 1 min. |
| 4 | Worker join is tested in about 12 scripts, deprovision in 6, the API reboot in 3, failover in 6. |
| 5 | The admin cluster is built 5 ways: `bootstrap.sh`, `fulltest.sh`, `rebuild-j3.sh`, `d1btest.sh`, `a7test.sh`. |
| 6 | `upload()` is copied into 4 scripts, and the worker boot and probe pod into several more. |
| 7 | `a7test.sh` uses the VIP 10.0.2.100, dead since J0. `j0test.sh` is covered by `jointest.sh`. `arm64test.sh` is covered by `imagejointest.sh IMG=builtin ARCH=aarch64`. |
| 8 | 14 scripts still send `"os": "alpine"`, a field that R4 of `generic-worker-ops-plan.md` removed. |
| 9 | 39 scripts were last changed by 2026-12-13, before pools, images and R1 to R6. They have not run since. |
| 10 | `testenv.sh` runs only on an arm64 Mac: `qemu-system-aarch64`, HVF, socket_vmnet, Homebrew firmware paths, arm64 cloud images. |
| 11 | macOS bash 3.2 brace-expands a JSON body with a comma inside `"$(...)"`. `check` then compares the wrong words and can pass. `imagetest.sh` hit this on its first run. |

## Decisions made

- The suite detects the host's OS and architecture at run time. Workers default to the host architecture.
- `EMULATE=1` runs the tests that need the other architecture under TCG. Without it they print `SKIP` with the reason.
- The suite must build images and run every stage on an x86_64 Linux host as well as on the arm64 Mac.
- Tests stop at the first failure, and every wait has a limit (as today).

## Decided 2026-12-28

1. **The Linux host** is a machine of the user's own. Its distribution and package names get recorded at step 1, and
   `doctor` checks the tools there.
2. **The external network on Linux** is a bridge `k8sapp0` with 192.168.105.1/24 and NAT, made once by
   `sudo testenv/host-setup.sh`. The VMs attach through QEMU's bridge helper (an `allow k8sapp0` line in
   `/etc/qemu/bridge.conf`). A rootless network (passt or slirp) cannot give the host a route to the external VIP.
3. **Old scripts are deleted** in step 3: `a7test.sh`, `j0test.sh`, `arm64test.sh`, `fulltest.sh`, `rebuild-j3.sh`
   and `bootstrap.sh`. `suite.sh --only` and `--from` replace them.

## Design

### Host layer in `testenv.sh`

| Setting | arm64 Mac | x86_64 Linux | Emulated (`EMULATE=1`) |
|---|---|---|---|
| QEMU | `qemu-system-aarch64` | `qemu-system-x86_64` | the other binary |
| Accelerator | `hvf` | `kvm` | `tcg` |
| Firmware | Homebrew `share/qemu` | `/usr/share/OVMF`, `/usr/share/AAVMF`, SeaBIOS | found by path search |
| Cloud images | arm64 | amd64 | not used: admin VMs always match the host |
| External network | socket_vmnet | bridge `k8sapp0` | as the host |
| Internal network | `vde_switch` | bridge `k8sapp1`, no host address | as the host |

Distribution QEMU builds often leave out VDE, so the Linux internal network is a second bridge (changed at step 1).
`testenv.sh doctor` lists what the host lacks: QEMU binaries, firmware files, `vde_switch`, the external network,
KVM access (`/dev/kvm`), Docker or Podman, free memory. Admin VMs always run the host architecture.

### Architecture per test

Each script declares what it needs with `needs ARCH...` from `lib.sh`. `needs` exits with code 77 and a `SKIP` line
when the host lacks the architecture and `EMULATE` is unset. The suite counts 77 as a skip.

| Needs | Tests |
|---|---|
| host architecture | most tests, the worker images that match the host |
| x86_64 | `efitest.sh` (x86_64 UEFI), `distrotest.sh` (BIOS), the Arch image |
| both | one mixed check: a cluster serves an x86_64 and an arm64 worker at once |

The iPXE arm64 binary comes from `/srv/tftp` on admin1, so no test keeps its own copy.

### Shared helpers in `lib.sh`

- `set +B` at the top, so bash never brace-expands a JSON body (finding 11).
- `upload`, `new_version`, `boot_worker ARCH MAC`, `wait_ready`, `probe`, `deprovision`, `sha` (portable sha256).
- `deploy` copies the repo and re-runs the installer once. `SKIP_DEPLOY=1`, which the suite sets inside a stage,
  makes it a no-op. Every script calls `deploy` in place of its own copy.

### Image builds

`testenv/build-images.sh` builds the recipes that match the host architecture, one at a time, with Docker or
Podman. With `EMULATE=1` it builds the others through `--platform` and qemu-user. On the Mac it quits Docker after
the last build, so the VM stages start with the memory free.

### `suite.sh`

One command, `testenv/suite.sh`, with `--from STAGE`, `--only STAGE` and `--list`. Each test writes its log to
`.state/suite/NN-name.log`. The suite prints PASS, FAIL or SKIP per test with its time, and lists the skips at the end.

| Stage | Cluster | Tests |
|---|---|---|
| 1 | no VMs | `make test` (`make lint` fails on findings already in the committed tree) |
| 2 | images | `build-images.sh` (skipped when the outputs are newer than the recipes) |
| 3 | admin1 clean install from a config file; admin2 running without an install | tui, d0, upload, j1, removal and wipe of admin2, j1b, join of admin2 |
| 4 | 2 admin nodes, no worker | lbpool (installs the pool), disco, queue, fw, switch |
| 5 | one worker of the host architecture | ipxe, auth, lease, status, pools, host, apps, lb (runs lbdb, lbtemplate, lbctl, lblistener, lbview), sshkeys, ssh, disk, imagejoin for built-in Alpine and each built image, d1 last |
| 6 | firmware and flavor | efi (needs x86_64), lts |
| 7 | admin3 joins inside imagesync | imagesync (`JOIN_ADMIN=3`), switch to admin3, image (failtest merged in), mvpcheck with the worker (3 admins and a worker fit in 16 GB) |
| 8 | admin3 removed while it leads Patroni, joined again by j3fail, then destructive, 3 admin VMs at most | d2 PART=leader, j3fail, d2 PART=admin1, d3 (with the D1b refused join of admin4), d4. Each test re-runs install.sh once at its end, on all nodes at the same time |
| 9 | Rocky 9 admin1 and admin2 from clean disks | distro |

Most scripts written before 2026-12-14 post from admin2, so stage 3 joins it. Stage 7 needs about 12.3 GB of VM
memory (3 admin nodes and a worker), stage 8 about 10 GB (3 admin nodes). The suite warns when Docker Desktop runs
on the Mac. A VM's disks go when no later test needs them, and all disks go at the end of a run. Each admin disk
grows to about 5 GB.

## Steps

1. **Host layer, 3 to 4 days.** Detection, the table above, `doctor`, `host-setup.sh` for the Linux bridge.
   Verify: `up`, `ssh`, `worker` and `down` on the Mac and on the Linux host.
2. **Shared helpers, 2 days.** `lib.sh` as above, `set +B`, `needs`. Verify: `make lint` passes, and 3 converted
   scripts pass on the Mac.
3. **Script updates, 2 to 3 days.** Remove `"os"` bodies, use the helpers, move tests to host-architecture workers,
   delete the 6 old scripts. Verify: each script passes on its own in its stage.
4. **`build-images.sh` and `suite.sh`, 2 days.** Verify: a full run on the Mac from clean disks, then
   `--from 6` after a forced failure resumes there.
5. **Linux run, 1 to 3 days.** A full run on the Linux host, images included. Verify: every stage passes, the
   summary lists the skips, and `EMULATE=1` runs the arm64 tests there.
6. **Docs, 1 day.** `testenv/README.md` for both hosts, `docs/install.md` test section.

## Step 1 results (2026-12-28)

- `testenv/host.sh` sets `HOST_OS`, `HOST_ARCH` and `HOST_FAMILY` (from `/etc/os-release` ID and ID_LIKE) and holds
  `vm_arch`, `uefi_fw`, `iso_tool`, `sha_sum` and `install_hint`. `testenv.sh`, `host-setup.sh` and later `lib.sh`
  source it.
- `vm_arch` picks HVF on the Mac, KVM on Linux when `/dev/kvm` is writable, and TCG otherwise. A foreign
  architecture stops with a message unless `EMULATE=1`.
- `uefi_fw` searches QEMU's own share folder, then the Debian, Fedora, Arch and openSUSE paths.
- x86_64 admin VMs boot with SeaBIOS on q35, with the NICs at PCI slots 1 and 2, so they are `enp0s1` and `enp0s2`
  as on aarch64.
- Workers default to the host architecture. On the Mac, an x86_64 worker now needs `EMULATE=1`.
- `testenv.sh doctor` reports each need as ok, MISSING (blocks the tests) or missing (blocks named tests), prints
  the memory, and ends with the install command for the distribution family.
- `host-setup.sh` makes the 2 bridges, the gateway address, forward and NAT rules (iptables, or nft without it,
  plus the firewalld trusted zone), dnsmasq for DNS on 192.168.105.1, and the bridge helper `allow` lines.
- Mac: `doctor` passes, a fresh admin VM came up with `enp0s1` and `enp0s2`, an arm64 worker reached iPXE on HVF, an
  x86_64 worker was refused without `EMULATE=1` and started on TCG with it. All runs also pass under macOS bash 3.2.
- Linux, in Docker containers on the Mac: family detection gave debian, fedora (Rocky 9) and arch. On Debian 13 the
  hinted packages installed and `doctor` found AAVMF and OVMF. In a privileged container, `host-setup.sh up` and
  `down` worked, an arm64 worker reached iPXE over the bridge helper, and an admin VM booted on TCG in 58 s, got its
  static address, answered SSH and resolved names through dnsmasq and NAT.
- x86_64 admin path, in a privileged amd64 container: the Debian amd64 image downloaded and verified, booted with
  SeaBIOS on q35 under TCG in 155 s, and the NICs came up as `enp0s1` and `enp0s2`.
- Not checked yet: a real Linux machine with KVM, Fedora and Arch firmware paths on disk, and firewalld.

## Risks

- TCG workers are slow. An `EMULATE=1` run on either host may take a full day.
- A GitHub job ends after 6 hours, so the suite may need a split at a stage boundary there.
- Hardware differences: KVM gives x86_64 workers SeaBIOS PXE, which the Mac never runs natively. New failures there
  are likely real.
