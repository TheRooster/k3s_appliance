"""k3s kubectl calls and the host jobs (poweroff, reboot)."""
import json
import os
import shutil
import subprocess

from .errors import OpFailed

# Worker deprovision (deprovision plan D1).
NODE_LABEL = "appliance/node-id"
POWEROFF_IMAGE = os.environ.get("POWEROFF_IMAGE", "docker.io/library/busybox:1.37@sha256:"
                                "a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec")
DRAIN_TIMEOUT = int(os.environ.get("DRAIN_TIMEOUT", "300"))
POWEROFF_WAIT = int(os.environ.get("POWEROFF_WAIT", "300"))
# A rebooted worker boots over the network and joins again (generic worker ops plan, R5).
REBOOT_WAIT = int(os.environ.get("REBOOT_WAIT", "900"))


def kubectl(*args, stdin=None, check=True, timeout=60):
    """Run k3s kubectl as root with the k3s admin kubeconfig. Returns stdout."""
    k3s = shutil.which("k3s") or "/usr/local/bin/k3s"
    proc = subprocess.run([k3s, "kubectl"] + list(args), input=stdin, capture_output=True, text=True,
                          timeout=timeout)
    if check and proc.returncode != 0:
        raise OpFailed("kubectl %s failed: %s" % (" ".join(args[:3]), (proc.stderr or proc.stdout).strip()[-800:]))
    return proc.stdout


def kubectl_result(*args, stdin=None, timeout=120):
    """Run k3s kubectl and return (exit code, stdout and stderr together), for a caller that shows the text."""
    k3s = shutil.which("k3s") or "/usr/local/bin/k3s"
    try:
        proc = subprocess.run([k3s, "kubectl"] + list(args), input=stdin, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "kubectl did not finish within %d seconds" % timeout
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def k8s_nodes(node_id):
    """Return {name: ready} for the k3s nodes that carry this worker's node-id label."""
    items = json.loads(kubectl("get", "nodes", "-l", "%s=%s" % (NODE_LABEL, node_id), "-o", "json"))["items"]
    return {i["metadata"]["name"]: any(c["type"] == "Ready" and c["status"] == "True"
                                       for c in i["status"].get("conditions", [])) for i in items}


def boot_ids(node_id):
    """Return {name: (ready, bootID)} for the k3s nodes that carry this worker's node-id label."""
    items = json.loads(kubectl("get", "nodes", "-l", "%s=%s" % (NODE_LABEL, node_id), "-o", "json"))["items"]
    return {i["metadata"]["name"]: (any(c["type"] == "Ready" and c["status"] == "True"
                                        for c in i["status"].get("conditions", [])),
                                    i["status"].get("nodeInfo", {}).get("bootID"))
            for i in items}


def host_job(name, node, command):
    """A Job pinned to the node (nodeName skips the scheduler, so the cordon does not stop it) that
    runs command (poweroff or reboot) in the host's own namespaces. Every init system has both commands."""
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": name, "namespace": "kube-system", "labels": {"app": "appliance-" + command}},
        "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 600, "template": {"spec": {
            "nodeName": node, "hostPID": True, "restartPolicy": "Never",
            "tolerations": [{"operator": "Exists"}],
            "containers": [{"name": command, "image": POWEROFF_IMAGE,
                            "command": ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", command],
                            "securityContext": {"privileged": True}}]}}},
    }
