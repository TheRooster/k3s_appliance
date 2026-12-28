"""Code shared by the admin backend and the reconciler services."""
import os

# NOTIFY channels: the config write path wakes the reconcilers, the backend wakes the join services.
CONFIG_CHANNEL = "config_changed"
JOIN_CHANNEL = "admin_join"
# A worker image version became ready or went (worker images plan, step 6).
IMAGE_CHANNEL = "worker_images"


def node_id(path=None):
    """The id of this admin node. path defaults to NODE_ID_FILE."""
    path = path or os.environ.get("NODE_ID_FILE", "/etc/k8s-appliance/node-id")
    with open(path) as f:
        return f.read().strip()
