"""The inventory and the ansible-playbook run."""
import json
import os
import subprocess
import tempfile
import time

PLAY_INPUTS = os.environ.get("PLAY_INPUTS", "/var/lib/k8s-appliance/install/play-inputs.json")
SSH_KEY = os.environ.get("APPLIANCE_SSH_KEY", "/etc/k8s-appliance/secrets/appliance_ssh_key")
KNOWN_HOSTS = os.environ.get("ADMIN_JOIN_KNOWN_HOSTS", "/etc/k8s-appliance/admin-join/known_hosts")
LOG_DIR = os.environ.get("ADMIN_JOIN_LOG_DIR", "/var/log/k8s-admin-join")


# Inputs that differ per node. They go in the inventory, because extra vars override host vars.
PER_HOST = ("internal_ip", "internal_iface", "mode")


def joiner_priority(nodes):
    """Joiners take a lower VRRP priority than every existing member (design doc 4.3 step 7)."""
    return max(1, min(n[3] for n in nodes) - 10) if nodes else 150


def build_inventory(me, nodes, joiner=None, joiner_prio=None):
    """Return (inventory dict, known_hosts text). joiner is (hostname, address, iface, host_key),
    or None for a play over the admin nodes alone."""
    ssh = {"ansible_user": "root", "ansible_ssh_private_key_file": SSH_KEY,
           "ansible_ssh_common_args": "-o UserKnownHostsFile=%s -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes"
                                      % KNOWN_HOSTS}
    hosts, pins = {}, []
    for nid, ip, iface, prio, key in nodes:
        hv = {"internal_ip": ip, "internal_iface": iface, "mode": "bootstrap", "vrrp_priority": prio,
              "ansible_python_interpreter": "auto_silent"}
        if nid == me:
            hv["ansible_connection"] = "local"
        else:
            hv.update(ssh, ansible_host=ip)
            pins.append("%s %s" % (ip, key))
        hosts[nid] = hv
    if joiner:
        name, address, iface, key = joiner
        hosts[name] = dict(ssh, ansible_host=address, internal_ip=address, internal_iface=iface, mode="join",
                           vrrp_priority=joiner_prio, ansible_python_interpreter="auto_silent")
        pins.append("%s %s" % (address, key))
    # The roles create shared secrets and certificates on the controller and copy them from there.
    return {"all": {"hosts": hosts, "vars": {"join_controller": me}}}, "\n".join(pins) + "\n"


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def run_playbook(name, inventory, pins, log_name, progress, extra=None):
    """Run installer/ansible/<name> with the install inputs. Returns (exit code, log path, the
    fatal lines or the tail of the output). progress(text) gets the current task now and then."""
    with open(PLAY_INPUTS) as f:
        inputs = json.load(f)
    os.makedirs(os.path.dirname(KNOWN_HOSTS), mode=0o700, exist_ok=True)
    write_private(KNOWN_HOSTS, pins)
    os.makedirs(LOG_DIR, mode=0o700, exist_ok=True)
    log_path = os.path.join(LOG_DIR, "%s.log" % log_name)
    playbook = os.path.join(inputs["repo_dir"], "installer", "ansible", name)
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_RETRY_FILES_ENABLED="0", ANSIBLE_FORCE_COLOR="0")
    tail, errors = [], []
    with tempfile.TemporaryDirectory() as work:
        write_private(os.path.join(work, "inventory.json"), json.dumps(inventory))
        play_vars = {k: v for k, v in inputs.items() if k not in PER_HOST}
        play_vars.update(extra or {})
        write_private(os.path.join(work, "inputs.json"), json.dumps(play_vars))
        cmd = ["ansible-playbook", "-i", os.path.join(work, "inventory.json"), playbook,
               "-e", "@" + os.path.join(work, "inputs.json")]
        last_write = 0.0
        with open(log_path, "a") as out, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                          text=True, env=env) as proc:
            for line in proc.stdout:
                out.write(line)
                tail = (tail + [line.rstrip()])[-15:]
                # The error lines say why a host failed. The tail is mostly the recap of other hosts.
                if line.startswith(("fatal:", "failed:")) and len(errors) < 10:
                    errors.append(line.rstrip()[:500])
                if line.startswith(("TASK [", "PLAY [")) and time.monotonic() - last_write > 3:
                    progress(line.strip(" *\n")[:200])
                    last_write = time.monotonic()
            rc = proc.wait()
    return rc, log_path, "\n".join(errors or tail)
