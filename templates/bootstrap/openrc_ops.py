"""Init adapter for OpenRC (built-in Alpine). The backend appends this file to common_ops.py, so it has no imports."""
# ruff: noqa: F821


class OpenRC:
    name = "openrc"
    log = "/var/log/%s.log"      # the k3s installer's OpenRC service writes its output here

    def detect(self):
        return os.path.isdir("/run/openrc")

    def start(self, service):
        _run(["rc-service", service, "start"], check=False)

    def restart(self, service):
        _run(["rc-service", service, "restart"], check=False)

    def state(self, service):
        out = _run(["rc-service", service, "status"], check=False).stdout
        if "started" in out:
            return "running"
        return "starting" if "starting" in out else "stopped"

    def logs(self, service):
        try:
            with open(self.log % service) as f:
                return f.read()
        except OSError:
            return ""

    def report(self, service):
        return [["rc-service", service, "status"],
                ["sh", "-c", "grep -E 'level=(error|fatal)' %s | tail -n 15" % (self.log % service)],
                ["sh", "-c", "grep -E 'output_log|error_log|command' /etc/init.d/%s" % service]]


INITS.append(OpenRC())
