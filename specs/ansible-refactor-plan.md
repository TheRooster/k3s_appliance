# Ansible Refactor Plan

Status 2026-12-07: Tasks A1 to A7 done, every acceptance test passed on a clean QEMU VM.
Open questions 1 and 2 were answered by assumption (QEMU only, ansible-core 2.14). Question 3 is open.

Derived from the evaluation of `installer/` on 2026-12-06. Target: the same admin node install as
Task 20, built from Ansible roles that a bash wrapper applies to the local host. Behavior on the
node stays the same, so the Task 19 and Task 20 acceptance tests are the regression suite.

---

## Why

- Re-runs converge. The current `done` list skips a finished step and never corrects drift.
- Services restart only when their config changed. The current steps run 14 unconditional restarts.
- Generated secrets stay stable. Step 5 sets a new Kea password on every run today.
- Facts (`ansible_architecture`, `ansible_os_family`) choose packages and paths at runtime. This
  keeps the no-environment-assumptions rule and opens a path past Debian-only package names.
- An inventory with per-host vars fits the join path (design doc 4.3) later.
- `--check --diff` shows what a run would change on an installed node.

## Scope

**In scope**
- Every action in `installer/steps/03-*.sh` to `19-*.sh`, `installer/lib.sh` and `installer/kea_boot.py`.
- The bash wrapper: input collection, validation, internal address assignment, Ansible bootstrap.
- Debian family packages (current state), with the per-family structure ready for more.

**Out of scope**
- The join path (4.3). Roles take per-host vars so it can follow, but nothing is built for it.
- The runtime reconciler (`reconciler/`) and the backend. Their code does not change.
- Worker boot content (`templates/worker/`, `templates/bootstrap/`).

---

## Design rules

1. **ansible-core only.** Use `ansible.builtin` modules. No collections, so a distro `ansible-core`
   package is enough and no Galaxy download is needed at install time.
2. **Local connection.** The wrapper runs `ansible-playbook -c local -i localhost,`. No SSH, no
   control node.
3. **The reconciler owns its files.** nginx token map, haproxy, keepalived and iptables configs are
   written by the reconcilers from Postgres (design doc 8). Ansible writes those files only before
   the reconciler exists (first install, roles before `reconcilers`). After that, a role seeds
   `config_data` and `config_templates` through `reconciler.seed`, and the reconciler renders.
   This is the same rule `reseed_config` in `lib.sh` follows today.
4. **Secrets are generated once.** Each secret lives in a root-only file under
   `/etc/k8s-appliance/secrets/`. A task creates it when missing and reads it after. No task
   logs a secret (`no_log: true`).
5. **Every task is idempotent and check-safe.** `command` and `shell` tasks have `creates`,
   `changed_when` or a read-only probe. Read-only probes set `check_mode: false` so `--check` works.
6. **Restarts go through handlers.** A role notifies `restart X` when a template or unit changes.
7. **No hardcoded values.** Interface names, binary paths, Postgres version and architecture come
   from facts or probes, as the bash steps do now.

---

## Target layout

```
installer/
  install.sh                  wrapper: inputs, validation, address, bootstrap, run
  ansible/
    site.yml                  role order for the bootstrap path
    group_vars/all.yml        derived values (VIP, pool, ports) from the wrapper inputs
    vars/Debian.yml           package names and service names for the Debian family
    roles/
      common/                 facts: interfaces, VIP, pool range, upstream DNS; package vars
      etcd/
      postgres_patroni/
      app_db/                 Kea schema init plus Alembic migrations (was in steps 5, 13, 19)
      kea/                    includes the boot classes from kea_boot.py
      tftp_ipxe/
      nginx_internal/
      iptables/
      keepalived/
      k3s_server/
      reconcilers/
      haproxy/
      admin_backend/          steps 12 (backend part), 13, 14, 15, 17: code, unit, env, first user
      bootstrap_scripts/      step 16
      worker_boot/            step 18
      node_sync/              step 19
```

Steps 13, 14, 15 and 17 each copy the backend and restart it. One `admin_backend` role does that
once, with its config split into task files.

---

## Wrapper contract

The input half of today's `install.sh` stays in bash. The step loop goes away.

1. Parse flags, then the config file, then prompts (unchanged).
2. Validate every input (unchanged, including `--check`).
3. Refuse a conflicting re-run (CIDR, VIP or interface differs from the record). Unchanged.
4. Assign the internal `.2` address (unchanged).
5. Install `ansible-core` with the host package manager when missing. Fail clearly on an
   unsupported package manager.
6. Write the inputs to a vars file in a 0700 directory. The admin password goes in a separate
   0600 file that the wrapper deletes after the run.
7. Run `ansible-playbook -c local -i localhost, site.yml -e @vars -e @secret`. Pass `--check --diff`
   through when the operator asks for it. Log to `/var/log/k8s-appliance-install.log`.
8. Print the play recap and the admin UI address.

The `done` list is removed. A re-run applies every role and changes nothing on a converged node.

---

## Task list

Each task ends with its acceptance tests. Tests run in the QEMU test environment (`testenv/`).

#### Task A1: Scaffolding and wrapper

- Create the layout above with empty roles and `site.yml`.
- Change `install.sh` to steps 1 to 8 of the wrapper contract.
- `common` role: facts for internal and external interface, VIP (`.1`), admin block, pool start
  (`.33`), upstream DNS, package and service names from `vars/<os_family>.yml`.

Acceptance tests
- [x] On a clean VM, the wrapper installs `ansible-core` and runs an empty play with exit 0.
- [x] An unsupported OS family fails in `common` with a message that names the family.
- [x] `--check` still validates and changes nothing.

#### Task A2: Data layer roles (steps 3 and 4, plus migrations)

- `etcd`: CA and leaf certs created only when missing, unit, single member.
- `postgres_patroni`: drop the default cluster once, Patroni config, generated passwords kept.
- `app_db`: Kea schema init when `kea-admin db-version` fails, then `alembic upgrade head` as the
  postgres user. `changed_when` compares the revision before and after.

Acceptance tests
- [x] etcd `endpoint health` is OK. Patroni leader is up. Alembic is at the latest revision.
- [x] A second run reports `changed=0` for these roles.

#### Task A3: Network service roles (steps 5 to 9)

- `kea`: config template with the boot classes (logic from `kea_boot.py`), DB password generated
  once (fixes the step 5 regeneration).
- `tftp_ipxe`, `nginx_internal`: unchanged behavior.
- `iptables`, `keepalived`: write the file directly only when the reconciler units do not exist.
  Otherwise seed the pipeline (design rule 3).

Acceptance tests
- [x] Kea leases from `.33`, TFTP serves the iPXE binaries, `/ipxe/boot.ipxe` returns 200.
- [x] Both VIPs are up. NAT and the `APPL-*` chains are loaded.
- [x] A second run reports `changed=0`, and Kea keeps its process (no restart).

#### Task A4: k3s and reconcilers (steps 10 and 11)

- `k3s_server`: install with the pinned or stable version, external etcd, agent token kept.
- `reconcilers`: package copy, roles, env files, units, seeds.

Acceptance tests
- [x] `admin1` is `Ready` with the `NoSchedule` taint. All four reconcilers report `ok`.
- [x] A second run changes nothing and does not restart k3s.

#### Task A5: Admin backend, haproxy, bootstrap scripts (steps 12 to 17)

- `haproxy`: seeded through the pipeline.
- `admin_backend`: code, unit with `PYTHONPATH`, TLS cert created once, session key kept, first
  admin user created only when absent.
- `bootstrap_scripts`: operation library and template rows.

Acceptance tests
- [x] Admin login works on the external VIP. External `/inventory/` and `/bootstrap/` return 404.
- [x] A second run does not change the admin password or the session key.

#### Task A6: Worker boot and node sync (steps 18 and 19)

- `worker_boot`: Alpine netboot files per architecture (download only when size differs),
  manifest, apkovl with `etc/.default_boot_services`.
- `node_sync`: service account, token and CA files, role, unit.

Acceptance tests
- [x] The Task 19 acceptance tests pass: worker joins `Ready`, status `active`, second MAC joins,
      power cycle rejoins.
- [x] `k8s_ready` follows the node state.

#### Task A7: Parity and removal

- Run the Task 20 acceptance tests against the new wrapper.
- Delete `installer/steps/`, the step loop, `kea_boot.py` and the parts of `lib.sh` that roles replaced.
- Update the README and memory notes.

Acceptance tests
- [x] Task 20 tests 1 to 4 pass on a clean VM.
- [x] A second full run reports `changed=0` for every role.
- [x] `install.sh --check --diff` on an installed node reports no changes.

---

## Risks

- **Rewrite size.** About 1,700 tested lines. Mitigation: keep `installer/steps/` until Task A7, so
  the old installer still works during the refactor.
- **Reconciler conflict.** A role that writes a reconciler-owned file after install causes a revert
  loop. Mitigation: design rule 3, and an acceptance test that the reconciler status stays `ok`
  after a second run.
- **Check mode gaps.** Tasks that read live state (psql, kubectl) can fail under `--check`.
  Mitigation: design rule 5.
- **Slower runs.** Ansible adds fact gathering and per-task overhead. A full run likely takes a
  few minutes longer than the 7.5 minute bash install.

## Open questions

1. Molecule tests per role need Docker, which is not running on the development Mac. Test only in
   the QEMU environment, or set up Docker for Molecule?
2. Minimum `ansible-core` version: 2.14 (Debian 12) is the proposed floor.
3. Should the join path (4.3) follow right after Task A7, or stay deferred?
