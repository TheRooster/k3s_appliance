#!/bin/bash
# Usage (root, on the build host): check-image.sh ROOT
# Run it after the root tree is complete and before mksquashfs.
# Prints "ok NAME" or "MISSING NAME" per check. Exits 1 when any check fails.
# Test switch: CHECK_IMAGE_NO_CHROOT=1 skips chroot, so it runs without root.
# It looks up commands in ROOT/usr/bin, ROOT/usr/sbin, ROOT/bin and ROOT/sbin,
# and runs ROOT's python3 directly. Use it only with a fake tree.
set -u
[ $# -eq 1 ] && [ -d "$1" ] || { echo "usage: check-image.sh ROOT" >&2; exit 2; }
root=${1%/}
missing=()

report() { # report NAME STATUS(0 = ok)
  if [ "$2" -eq 0 ]; then echo "ok $1"; else echo "MISSING $1"; missing+=("$1"); fi
}

has_cmd() {
  if [ "${CHECK_IMAGE_NO_CHROOT:-}" = 1 ]; then
    PATH="$root/usr/bin:$root/usr/sbin:$root/bin:$root/sbin" command -v "$1" >/dev/null 2>&1
  else
    chroot "$root" sh -c "command -v $1" >/dev/null 2>&1
  fi
}

py_ok() {
  local code='import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'
  if [ "${CHECK_IMAGE_NO_CHROOT:-}" = 1 ]; then
    "$root/usr/bin/python3" -c "$code" >/dev/null 2>&1
  else
    chroot "$root" python3 -c "$code" >/dev/null 2>&1
  fi
}

any_file() { # any_file PATH...: true when one of them is a file
  local f
  for f in "$@"; do [ -f "$f" ] && return 0; done
  return 1
}

any_file "$root/usr/lib/systemd/systemd" "$root/lib/systemd/systemd"; report systemd $?

if has_cmd python3; then
  py_ok; report python3 $?
else
  report python3 1
fi

for c in curl iptables ip modprobe mkfs.ext4 mkfs.xfs blkid vgchange mdadm; do
  has_cmd "$c"; report "$c" $?
done

any_file "$root/etc/ssl/certs/ca-certificates.crt" "$root/etc/pki/tls/certs/ca-bundle.crt"; report ca-certificates $?

[ -x "$root/usr/local/sbin/k8s-appliance-hook" ]; report k8s-appliance-hook $?

# systemd starts the hook through the enabled unit, OpenRC through the local.d wrapper and the local service.
enabled=1
for l in "$root"/etc/systemd/system/*.wants/k8s-appliance.service; do
  [ -L "$l" ] && enabled=0
done
[ -x "$root/etc/local.d/k8s-appliance.start" ] && [ -e "$root/etc/runlevels/default/local" ] && enabled=0
report hook-enabled $enabled

if grep -q '^SELINUX=enforcing' "$root/etc/selinux/config" 2>/dev/null; then
  found=1
  for d in "$root"/var/lib/selinux/*/active/modules/*/k3s; do
    [ -d "$d" ] && found=0
  done
  report k3s-selinux $found
fi

if [ ${#missing[@]} -gt 0 ]; then
  echo "check-image: ${#missing[@]} missing: ${missing[*]}"
  exit 1
fi
