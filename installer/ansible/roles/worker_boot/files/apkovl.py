"""Build the generic Alpine overlay (apkovl): the default-services marker, the hook that fetches and runs
k8s_script=URL with its OpenRC local.d wrapper, the local service in the default runlevel, and /etc/apk/world.
Alpine's initramfs installs the packages in world (and alpine-base) before the system starts, so the
node has the tools of the image contract (worker-images/README.md) and the bootstrap installs nothing.
Usage: apkovl.py HOOK_DIR OUT_FILE PACKAGE... HOOK_DIR is worker-images/hook, the files every image ships.
Same input gives the same bytes (tar and gzip mtime 0).
Prints "changed" when OUT_FILE got new content.
"""
import gzip
import io
import os
import sys
import tarfile

hook, out = sys.argv[1:3]
packages = sorted(set(sys.argv[3:]))
buf = io.BytesIO()
with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as tar:
    def add(info, data=None):
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        info.mtime = 0
        tar.addfile(info, io.BytesIO(data) if data is not None else None)
    for d in ("etc", "etc/apk", "etc/local.d", "etc/runlevels", "etc/runlevels/default", "usr", "usr/local",
              "usr/local/sbin"):
        i = tarfile.TarInfo(d)
        i.type = tarfile.DIRTYPE
        i.mode = 0o755
        add(i)
    # Without this marker, Alpine's init skips its default boot services whenever an apkovl is
    # present. That includes modloop, so no kernel module (nf_tables, br_netfilter) would load.
    i = tarfile.TarInfo("etc/.default_boot_services")
    i.mode = 0o644
    add(i, b"")
    for name, dest in (("k8s-appliance.start", "etc/local.d/"), ("k8s-appliance-hook", "usr/local/sbin/")):
        body = open(os.path.join(hook, name), "rb").read()
        i = tarfile.TarInfo(dest + name)
        i.mode = 0o755
        i.size = len(body)
        add(i, body)
    world = "".join(p + "\n" for p in packages).encode()
    i = tarfile.TarInfo("etc/apk/world")
    i.mode = 0o644
    i.size = len(world)
    add(i, world)
    i = tarfile.TarInfo("etc/runlevels/default/local")
    i.type = tarfile.SYMTYPE
    i.linkname = "/etc/init.d/local"
    i.mode = 0o777
    add(i)
data = buf.getvalue()
try:
    if open(out, "rb").read() == data:
        sys.exit(0)
except FileNotFoundError:
    pass
with open(out + ".tmp", "wb") as f:
    f.write(data)
os.chmod(out + ".tmp", 0o644)
os.replace(out + ".tmp", out)
print("changed")
