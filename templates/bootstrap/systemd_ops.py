"""Init adapter for systemd. The backend appends this file to common_ops.py, so it has no imports."""
# ruff: noqa: F821


class Systemd:
    name = "systemd"

    def detect(self):
        return os.path.isdir("/run/systemd/system")      # the test of sd_booted(3)

    def start(self, service):
        # --no-block: join_k3s waits for the registration itself and restarts an agent that stopped.
        _run(["systemctl", "start", "--no-block", service], check=False)

    def restart(self, service):
        _run(["systemctl", "restart", "--no-block", service], check=False)

    def state(self, service):
        out = _run(["systemctl", "is-active", service], check=False).stdout.strip()
        if out == "active":
            return "running"
        return "starting" if out in ("activating", "reloading") else "stopped"

    def logs(self, service):
        return _run(["journalctl", "-u", service, "-o", "cat", "--no-pager"], check=False).stdout

    def report(self, service):
        return [["systemctl", "status", "--no-pager", service],
                ["journalctl", "-u", service, "-o", "cat", "--no-pager", "-n", "30"]]


INITS.append(Systemd())
