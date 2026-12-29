# K8S Appliance

K8S Appliance turns bare-metal machines into a k3s cluster. **Admin nodes** run DHCP, network boot, a database,
the k3s control plane and a web UI. **Worker nodes** need no installed OS: they boot Alpine from the network on
every start.

## Requirements

| Item | Requirement |
|---|---|
| Admin node OS | Debian 12, Ubuntu 24.04 or Rocky Linux 9. All admin nodes of a cluster run the same one |
| Admin node network | 2 interfaces: external (has the default route) and internal (isolated segment) |
| Admin node size | The test VMs have 2 CPUs, 3 to 4 GB of memory and a 20 GB disk. No minimum is measured |
| Worker | x86_64 (BIOS or UEFI) or arm64 (UEFI), set to boot from the network, Secure Boot off |
| Addresses | A private IPv4 network of /26 or larger, and 1 free address on the external subnet |
| Internet | Admin nodes download packages. Workers reach the internet through the admin nodes |

The admin node tests ran on arm64 virtual machines.

## Quick install

On a fresh machine, from a copy of this repository:

```
sudo installer/install.sh
```

The installer asks for the internal network, the external address and the first UI user, on whiptail screens
when whiptail is installed. Then open
`https://EXTERNAL_VIP:8443/ui/`, the dashboard. Apps are on `/ui/apps/`, pools on `/ui/pools/` and nodes on `/ui/nodes/`. All pages ask for a
login. The certificate is self-signed.

## Documentation

| Document | Content |
|---|---|
| [Install guide](docs/install.md) | First node, more admin nodes, workers |
| [Architecture](docs/architecture.md) | Networks, services, worker boot, configuration pipeline |
| [Operations](docs/operations.md) | Remove nodes, recover a failed join, upgrade, logs |
| [Backup and restore](docs/backup-restore.md) | Daily backups, restore of the database and etcd |
| [Certificate rotation](specs/etcd-cert-rotation.md) | etcd certificates |
| [Design document](specs/design-doc.md) | The original design. Parts differ from the current code |
| [Feature roadmap](specs/feature-roadmap.md) | Planned features |

## Repository

| Path | Content |
|---|---|
| `installer/` | `install.sh` (inputs and validation), `join.sh` and `ansible/` (roles applied to the node) |
| `backend/` | Flask admin backend and UI |
| `reconciler/` | Config reconcile daemons, node status sync and the join service |
| `appliance_common/` | Code shared by the backend and the reconciler |
| `templates/` | Worker boot scripts and service config templates |
| `migrations/` | Alembic database migrations |
| `testenv/` | QEMU test environment (macOS on Apple Silicon) and VM tests |

## UI development

```
testenv/ui/devui.sh    # http://localhost:8080/ui/ (user admin, password appliance)
```

Runs the real backend with demo data on this machine: no VM, no cluster, no root. Operations are simulated.
Edits in `backend/app/static/` show on a page reload. `--reset` makes the demo data anew.

## Checks

```
make test    # unit tests, no VM needed
make lint    # ruff, shellcheck, ansible syntax check and ansible-lint
```

Both create `.venv` on the first run. `make lint` reports known findings
([baseline](specs/lint-baseline-2026-12-10.md)).

The VM tests are in `testenv/tests/`. They need `TEST_ADMIN_PASSWORD`, the admin UI password of the test cluster.
`testenv/tests/fulltest.sh` erases the admin1 and admin2 test disks.
