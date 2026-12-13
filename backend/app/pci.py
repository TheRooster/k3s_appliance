"""PCI display adapters of a worker: names from the PCI id database, and which ones count as discrete.

The id database comes from the hwdata package (Debian family and EL9) or pciutils. Without it the ids are
kept and no names are shown."""
import functools
import os
import re

IDS_FILES = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids")
# Adapters that are no graphics or compute card: server management controllers and virtual adapters.
# A Matrox card in a server is nearly always its management controller, so the whole vendor is listed.
NOT_DISCRETE_VENDORS = frozenset({"1a03", "102b", "1234", "1af4", "15ad", "1b36", "80ee", "1414"})
SLOT = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
HEX4 = re.compile(r"^[0-9a-f]{4}$")


@functools.lru_cache(maxsize=1)
def _ids():
    """{vendor id: (vendor name, {device id: device name})}."""
    for path in IDS_FILES:
        if not os.path.exists(path):
            continue
        vendors, current = {}, None
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("#") or not line.strip() or line.startswith("\t\t"):
                    continue
                if line.startswith("\t"):
                    device, _, name = line.strip().partition("  ")
                    if current is not None and HEX4.match(device):
                        current[1][device] = name.strip()
                elif HEX4.match(line[:4]) and line[4:6] == "  ":
                    current = (line[6:].strip(), {})
                    vendors[line[:4]] = current
                else:
                    current = None
        return vendors
    return {}


def lookup(vendor_id, device_id):
    """(make, model) from the id database, None for a name it does not have. A model written as
    GP104 [GeForce GTX 1080] is shown as GeForce GTX 1080."""
    vendor = _ids().get(vendor_id)
    if vendor is None:
        return None, None
    model = vendor[1].get(device_id)
    if model:
        bracket = re.search(r"\[(.+)\]", model)
        model = bracket.group(1) if bracket else model
    return vendor[0], model


def is_discrete(slot, vendor_id):
    """A display adapter off PCI bus 0 that is no management or virtual adapter. An integrated GPU sits on
    bus 0 (Intel) and some AMD parts do not, so the answer is a good guess and no more."""
    return slot.split(":")[1] != "00" and vendor_id not in NOT_DISCRETE_VENDORS
