"""Join controller service k8s-admin-join (join path plan J1). Runs as root on every admin node.

Waits for confirmed join requests whose controller is this node, and for requested node operations
(node_ops, deprovision plan D0) that any admin node may run: NOTIFY on channel admin_join from the
backend, plus a poll every ADMIN_JOIN_POLL seconds (default 30). One join or operation runs at a time
across all admin nodes. A transaction advisory lock serialises the claims, and the running item holds
a lease that a thread renews (LEASE_SECONDS). An item whose lease ran out is marked failed by the next
node that looks, and a node that cannot renew its own lease exits, so systemd stops its playbook. For a join it pins the new node's SSH host key, builds the inventory from
admin_nodes plus the new node, and runs site.yml on every admin node. Progress and the result go
back to admin_join_tokens or node_ops. Needs ADMIN_JOIN_DSN.
"""
from .ansible import build_inventory, joiner_priority
from .queue import Lease

__all__ = ["Lease", "build_inventory", "joiner_priority"]
