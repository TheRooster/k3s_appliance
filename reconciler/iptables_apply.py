"""Load a rendered iptables-save file without flushing chains it does not declare.

Chains of k3s and flannel survive. A chain the file declares is emptied and refilled.
The file hooks its own chains into the built-in chains with -A, so a second load adds a
duplicate hook. This module deletes the duplicates, so each hook exists once.
Usage as a command: python3 -m reconciler.iptables_apply FILE
"""
import re
import subprocess
import sys

from reconciler.apps import find_bin, run, _result

HOOK = re.compile(r"^-A (\S+) -j (APPL-\S+)$")


def _hooks(path):
    seen, table = [], None
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line.startswith("*"):
                table = line[1:]
            m = HOOK.match(line)
            if m:
                seen.append((table, m.group(1), m.group(2)))
    return seen


def apply(path):
    restore = find_bin("iptables-restore")
    with open(path) as f:
        proc = run([restore, "--noflush"], stdin=f)
    if proc.returncode != 0:
        return _result(proc)
    ipt = find_bin("iptables")
    for table, chain, target in _hooks(path):
        # Count the hook in the live chain, then delete all but one.
        while True:
            live = run([ipt, "-t", table, "-S", chain]).stdout.splitlines()
            if sum(1 for l in live if l == "-A %s -j %s" % (chain, target)) <= 1:
                break
            run([ipt, "-t", table, "-D", chain, "-j", target])
    return True, ""


if __name__ == "__main__":
    ok, out = apply(sys.argv[1])
    if not ok:
        print(out, file=sys.stderr)
    sys.exit(0 if ok else 1)
