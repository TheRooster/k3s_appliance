# K8S Appliance

Specs: `specs/design-doc.md`, `specs/mvp-project-plan.md`.

| Path | Content |
|---|---|
| `installer/` | `install.sh` wrapper (inputs, validation, internal address) and `ansible/` (roles applied to the local host). Run `installer/install.sh --help` |
| `backend/` | Flask admin backend |
| `reconciler/` | Config pipeline write path and per-app reconcile daemons (design doc 8), installed by the `reconcilers` role |
| `templates/bootstrap/` | Bootstrap script templates (design doc 5.3) |
| `migrations/` | Alembic migrations, `DATABASE_URL` sets the target |

## Install (bootstrap a new cluster)

```
sudo installer/install.sh --config install.conf --non-interactive   # unattended
sudo installer/install.sh                                           # prompts for each missing input
sudo installer/install.sh --config install.conf --check             # validate only, change nothing
sudo installer/install.sh --config install.conf --check --diff      # also show what a run would change
```

`install.conf` holds `KEY=VALUE` lines: `CIDR`, `EXTERNAL_VIP`, `ADMIN_USER`, `ADMIN_PASSWORD`, `HA_POSTURE`,
optional `PG_DATA_DIR`, `INTERNAL_IFACE`. Mode 600 is required when the file holds a password.
The wrapper installs `ansible-core` (2.14 or later) when missing, then runs `installer/ansible/site.yml` with a
local connection. Every role converges: a re-run after a failure finishes the install, and a re-run on a finished
node reports `changed=0`. A different CIDR, VIP or interface is refused. Generated secrets live in
`/etc/k8s-appliance/secrets/` and stay the same across runs. The admin password is needed only until the first
admin user exists. Play output goes to `/var/log/k8s-appliance-install.log`.

## Checks

```
make test    # unit tests, no VM needed
make lint    # ruff, shellcheck, ansible syntax check and ansible-lint
```

Both create `.venv` on the first run. The VM tests are in `testenv/tests/`. They need `TEST_ADMIN_PASSWORD`, the admin
UI password of the test cluster. `testenv/tests/fulltest.sh` destroys the admin1 and admin2 disks.
