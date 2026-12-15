#!/bin/bash
# Usage (root, on a Debian host of the target architecture): build.sh OUTDIR
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); out=$1; arch=$(dpkg --print-architecture)
root=$(mktemp -d /var/tmp/img.XXXXXX)
trap 'umount -R "$root/proc" "$root/sys" 2>/dev/null || true; rm -rf --one-file-system "$root"' EXIT
debootstrap --variant=minbase trixie "$root" http://deb.debian.org/debian
mount -t proc proc "$root/proc"; mount -t sysfs sysfs "$root/sys"
printf '#!/bin/sh\nexit 101\n' > "$root/usr/sbin/policy-rc.d"; chmod 755 "$root/usr/sbin/policy-rc.d"
DEBIAN_FRONTEND=noninteractive chroot "$root" apt-get -y --no-install-recommends install \
  "linux-image-$arch" live-boot live-boot-initramfs-tools systemd-sysv systemd-resolved dbus udev kmod \
  iproute2 iptables curl ca-certificates python3 e2fsprogs xfsprogs lvm2 mdadm procps
install -m 755 "$here/../../hook/k8s-appliance-hook" "$root/usr/local/sbin/"
install -m 644 "$here/../../hook/k8s-appliance.service" "$root/etc/systemd/system/"
install -m 644 "$here/10-dhcp.network" "$root/etc/systemd/network/"
chroot "$root" systemctl enable k8s-appliance.service systemd-networkd.service systemd-resolved.service
chroot "$root" apt-get clean
rm -rf "$root/usr/sbin/policy-rc.d" "$root"/var/lib/apt/lists/* "$root"/usr/share/doc/* "$root"/usr/share/man/*
rm -f "$root"/etc/ssh/ssh_host_* ; : > "$root/etc/machine-id"; echo localhost > "$root/etc/hostname"
umount -R "$root/proc" "$root/sys"
mkdir -p "$out"
cp "$here/kernel-args" "$out/kernel-args"
cp "$root"/boot/vmlinuz-* "$out/vmlinuz"; cp "$root"/boot/initrd.img-* "$out/initrd"; chmod 644 "$out"/*
rm -f "$root"/boot/initrd.img-* "$root"/boot/vmlinuz-*
"$here/../../check-image.sh" "$root"
mksquashfs "$root" "$out/root.squashfs" -noappend -comp zstd -quiet -no-progress
ls -lh "$out"; (cd "$out" && sha256sum vmlinuz initrd root.squashfs)
