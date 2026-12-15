#!/bin/bash
# Usage (root, on a Rocky 9 host or container of the target architecture, needs squashfs-tools): build.sh OUTDIR
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); out=$1
root=$(mktemp -d /var/tmp/img.XXXXXX); chmod 755 "$root"
cleanup() {
  umount "$root/dev" "$root/sys" "$root/proc" 2>/dev/null || true
  if grep -q " $root/" /proc/self/mountinfo; then echo "mounts left under $root, not deleting" >&2; return; fi
  rm -rf --one-file-system "$root"
}
trap cleanup EXIT
# kernel-install would run a host-only dracut and write /boot entries; mask its plugins
mkdir -p "$root/dev" "$root/etc/kernel/install.d"
for p in 00-entry-directory 20-grub 50-dracut 51-dracut-rescue 90-loaderentry 90-uki-copy; do
  ln -s /dev/null "$root/etc/kernel/install.d/$p.install"
done
mount --bind /dev "$root/dev"
dnf -y --installroot="$root" --releasever=9 --setopt=install_weak_deps=False --nodocs \
  --repofrompath=rancher-k3s-common,https://rpm.rancher.io/k3s/stable/common/centos/9/noarch \
  --setopt=rancher-k3s-common.gpgcheck=1 --setopt=rancher-k3s-common.repo_gpgcheck=0 \
  --setopt=rancher-k3s-common.gpgkey=https://rpm.rancher.io/public.key install \
  rocky-release systemd kernel dracut-live NetworkManager python3 curl iptables-nft iproute e2fsprogs xfsprogs \
  lvm2 mdadm ca-certificates kmod selinux-policy-targeted policycoreutils container-selinux k3s-selinux \
  bash coreutils sed grep util-linux procps-ng
rm -f "$root"/etc/kernel/install.d/*.install
mount -t proc proc "$root/proc"; mount -t sysfs sysfs "$root/sys"
kver=$(cd "$root/lib/modules" && echo *)
chroot "$root" depmod -a "$kver"
chroot "$root" dracut --no-hostonly --no-hostonly-cmdline --add "livenet dmsquash-live" --force /boot/initrd "$kver"
install -m 755 "$here/../../hook/k8s-appliance-hook" "$root/usr/local/sbin/"
install -m 644 "$here/../../hook/k8s-appliance.service" "$root/etc/systemd/system/"
install -m 644 "$here/nm-k8s-appliance.conf" "$root/etc/NetworkManager/conf.d/"
chroot "$root" systemctl enable k8s-appliance.service NetworkManager.service NetworkManager-wait-online.service
grep -q '^SELINUX=enforcing' "$root/etc/selinux/config"
mkdir -p "$out"
cp "$here/kernel-args" "$out/kernel-args"
cp "$root/lib/modules/$kver/vmlinuz" "$out/vmlinuz"; cp "$root/boot/initrd" "$out/initrd"; chmod 644 "$out"/*
rm -f "$root/lib/modules/$kver/vmlinuz" "$root"/boot/*
rm -rf "$root"/var/cache/dnf/* "$root"/usr/share/doc/* "$root"/usr/share/man/*
rm -f "$root"/etc/ssh/ssh_host_* ; : > "$root/etc/machine-id"; echo localhost > "$root/etc/hostname"
umount "$root/dev" "$root/sys" "$root/proc"
"$here/../../check-image.sh" "$root"
# last step that writes to the tree: setfiles labels from the image's own policy and works with SELinux off on the host
fc=/etc/selinux/targeted/contexts/files/file_contexts
test -f "$root$fc"
chroot "$root" setfiles -m -F "$fc" /
mksquashfs "$root" "$out/root.squashfs" -noappend -comp zstd -xattrs -quiet -no-progress
ls -lh "$out"; (cd "$out" && sha256sum vmlinuz initrd root.squashfs)
