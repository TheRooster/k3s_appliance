"""Copy the iPXE binaries into the TFTP root under names that state their architecture, and write
the DHCP option 93 map (value -> file name). The admin node and its workers can differ in
architecture, so each binary is classified by its own content (PE machine field).
Usage: ipxe_binaries.py TFTP_ROOT MAP_FILE SOURCE_DIR... Prints "changed" or "unchanged".
"""
import filecmp
import glob
import json
import os
import shutil
import struct
import sys

root, map_path, *src_dirs = sys.argv[1:]

# PE machine field -> (name, DHCP option 93 values)
PE = {0x8664: ("efi-x86_64", (7, 9)), 0xAA64: ("efi-arm64", (11,)),
      0x014C: ("efi-ia32", (6,)), 0x01C2: ("efi-arm32", (10,))}

def efi_arch(path):
    with open(path, "rb") as f:
        head = f.read(4096)
    if head[:2] != b"MZ":
        return None
    off = struct.unpack_from("<I", head, 0x3C)[0]
    if head[off:off + 4] != b"PE\0\0":
        return None
    return PE.get(struct.unpack_from("<H", head, off + 4)[0])

def preference(path):
    # Full-driver ipxe.efi wins over snponly.efi when both exist for one architecture. EL9 names
    # them ipxe-x86_64.efi and ipxe-snponly-x86_64.efi.
    name = os.path.basename(path)
    return (0 if name in ("ipxe.efi", "undionly.kpxe") else 2 if "snponly" in name else 1, path)

found = {}
for d in src_dirs:
    for path in sorted(glob.glob(os.path.join(d, "*.efi")) + glob.glob(os.path.join(d, "*.kpxe")), key=preference):
        if path.endswith(".kpxe"):
            arch = ("bios-x86", (0,))
            ext = "kpxe"
        else:
            arch, ext = efi_arch(path), "efi"
        if arch and arch[0] not in found:
            found[arch[0]] = (path, ext, arch[1])

changed = False
boot_map = {}
for name, (path, ext, codes) in found.items():
    dest = "ipxe-%s.%s" % (name, ext)
    target = os.path.join(root, dest)
    if not (os.path.exists(target) and filecmp.cmp(path, target, shallow=False)):
        shutil.copyfile(path, target)
        changed = True
    os.chmod(target, 0o644)
    for code in codes:
        boot_map[str(code)] = dest

if not boot_map:
    sys.exit("no iPXE binaries found in: " + ", ".join(src_dirs))
text = json.dumps(boot_map, indent=2, sort_keys=True)
try:
    old = open(map_path).read()
except FileNotFoundError:
    old = None
if old != text:
    os.makedirs(os.path.dirname(map_path), exist_ok=True)
    with open(map_path, "w") as f:
        f.write(text)
    changed = True
print("changed" if changed else "unchanged")
