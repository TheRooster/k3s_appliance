#!/bin/bash
# Usage (root, x86_64, in an archlinux container or host with arch-install-scripts and squashfs-tools): build.sh OUTDIR
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); out=$1
# Arch has no releases, so the packages come from a dated Arch Linux Archive snapshot (YYYY/MM/DD).
# This is the only place the date is set.
snapshot=2026/12/10
[ "$(uname -m)" = x86_64 ] || { echo "x86_64 only" >&2; exit 1; }
work=$(mktemp -d /var/tmp/img.XXXXXX); chmod 755 "$work"; root=$work/root; mkdir "$root" "$work/hooks"
cleanup() {
  umount "$root/dev" "$root/sys" "$root/proc" 2>/dev/null || true
  if grep -q " $work/" /proc/self/mountinfo; then echo "mounts left under $work, not deleting" >&2; return; fi
  rm -rf --one-file-system "$work"
}
trap cleanup EXIT
# pacman keeps hook dirs outside the root; this one masks the host-only initramfs build of the mkinitcpio package
ln -s /dev/null "$work/hooks/90-mkinitcpio-install.hook"
cat > "$work/pacman.conf" <<EOF
[options]
Architecture = x86_64
SigLevel = Required DatabaseOptional
# the seccomp filter of the pacman download sandbox fails under x86_64 emulation
DisableSandbox
HookDir = $work/hooks/
[core]
Server = https://archive.archlinux.org/repos/$snapshot/\$repo/os/\$arch
[extra]
Server = https://archive.archlinux.org/repos/$snapshot/\$repo/os/\$arch
EOF
# pacman verifies packages against the host keyring, not the one in the new root
pacman-key --init; pacman-key --populate archlinux
pacstrap -G -M -C "$work/pacman.conf" "$root" base linux mkinitcpio mkinitcpio-archiso mkinitcpio-nfs-utils curl openssl \
  python iptables e2fsprogs xfsprogs lvm2 mdadm ca-certificates kmod
mount -t proc proc "$root/proc"; mount -t sysfs sysfs "$root/sys"; mount --bind /dev "$root/dev"
install -m 755 "$here/../../hook/k8s-appliance-hook" "$root/usr/local/sbin/"
install -m 644 "$here/../../hook/k8s-appliance.service" "$root/etc/systemd/system/"
install -m 644 "$here/10-dhcp.network" "$root/etc/systemd/network/"
install -m 644 "$here/mkinitcpio-k8s.conf" "$root/etc/"
chroot "$root" systemctl enable k8s-appliance.service systemd-networkd.service systemd-resolved.service
kver=$(cd "$root/usr/lib/modules" && echo [0-9]*)
chroot "$root" mkinitcpio -c /etc/mkinitcpio-k8s.conf -k "$kver" -g /boot/initrd
mkdir -p "$out"
cp "$here/kernel-args" "$out/kernel-args"
cp "$root/usr/lib/modules/$kver/vmlinuz" "$out/vmlinuz"; cp "$root/boot/initrd" "$out/initrd"; chmod 644 "$out/vmlinuz" "$out/initrd"
rm -f "$root/usr/lib/modules/$kver/vmlinuz" "$root"/boot/* "$root/etc/mkinitcpio-k8s.conf"
rm -rf "$root"/var/cache/pacman/pkg/* "$root"/usr/share/doc/* "$root"/usr/share/man/* "$root"/usr/share/info/*
rm -f "$root"/etc/ssh/ssh_host_* ; : > "$root/etc/machine-id"; echo localhost > "$root/etc/hostname"
umount "$root/dev" "$root/sys" "$root/proc"
ln -sf ../run/systemd/resolve/stub-resolv.conf "$root/etc/resolv.conf"
"$here/../../check-image.sh" "$root"
mksquashfs "$root" "$out/airootfs.sfs" -noappend -comp zstd -quiet -no-progress
ls -lh "$out"; (cd "$out" && sha256sum vmlinuz initrd airootfs.sfs)
