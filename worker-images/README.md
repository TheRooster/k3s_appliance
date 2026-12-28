# Worker images

The appliance can boot a node pool from an image you build. This file is the contract the image must meet.

## Files per architecture
Each architecture (for example x86_64, arm64) has flat files, each with a role:
- `kernel`: a kernel.
- `initrd`: an initramfs that fetches the rest over HTTP into RAM.
- Any other role the initramfs needs, such as `root` (a squashfs root image). Role names are lowercase letters, digits and `_`, 8 roles at most.

You also give the image one line of kernel arguments, and each architecture can add its own line.

## How the appliance serves them
`http://<internal ip>/ipxe/images/<name>/<version>/<arch>/<file>`

The appliance writes this kernel line:

`initrd=<initrd> ip=dhcp BOOTIF=01-<mac> k8s_script=<url>`, then the image's kernel arguments, then the architecture's.

Two placeholders work in the kernel arguments:
- `{url:<role>}` is the URL of the file of that role, such as `{url:root}`.
- `{base_url}` is the URL of the arch directory, with a trailing slash.

Built-in Alpine is an image of this kind: roles `kernel`, `initrd`, `modloop` and `apkovl`, and the arguments `alpine_repo=... modloop={url:modloop} apkovl={url:apkovl}`.

Linux uses the last `console=` as /dev/console and skips a missing device. The Debian and Rocky recipes list both the x86_64 serial console and the arm64 one. Arch is x86_64 only and lists ttyS0.

## File names
Letters, digits, dot, dash and underscore. No leading dot. At most 128 characters.

## Required contents
- An init system with an adapter in `templates/bootstrap/` (`systemd_ops.py`, `openrc_ops.py`). The hook bundle starts the hook on systemd and on OpenRC.
- DHCP on the boot interface, with the MAC as client id.
- python3 3.9 or newer.
- curl, iptables, ip, modprobe, mkfs.ext4, mkfs.xfs, blkid.
- LVM (vgchange) and mdadm.
- CA certificates.
- k3s-selinux, when SELinux is enforcing.

## Hook bundle
Every image, built-in Alpine included, runs the same hook. Install `hook/k8s-appliance-hook` to `/usr/local/sbin/k8s-appliance-hook`, mode 755. It needs curl or wget. Then start it with the init system:
- systemd: `hook/k8s-appliance.service` to `/etc/systemd/system/`, then `systemctl enable k8s-appliance.service` (in a chroot). The unit runs only when `k8s_script` is on the kernel command line.
- OpenRC: `hook/k8s-appliance.start` to `/etc/local.d/`, mode 755, and the `local` service in the default runlevel. The wrapper logs to `/var/log/k8s-appliance.log` and the console, and keeps a DHCP client on the interface of the default route through ifupdown.

The hook fetches the `k8s_script` URL and runs it.

## Check before packing
Run `check-image.sh ROOT` as root on the build host, after the root tree is complete and before `mksquashfs`. It prints `ok NAME` or `MISSING NAME` per check and exits 1 when one is missing.

## Recipes
Each recipe is `build.sh OUTDIR`. It writes `vmlinuz`, `initrd`, the root file and a copy of `kernel-args` to OUTDIR, then prints sha256 sums. Each build runs `check-image.sh` before `mksquashfs`.
- `recipes/debian13`: Debian 13 host of the target architecture, as root. Uses live-boot. Root file `root.squashfs`.
- `recipes/rocky9`: Rocky 9 host or container of the target architecture, as root, with squashfs-tools. Uses dracut livenet, SELinux enforcing. Root file `root.squashfs`.
- `recipes/arch`: x86_64 Arch host or container with arch-install-scripts and squashfs-tools, as root. Uses mkinitcpio-archiso. Root file `airootfs.sfs`.

The Arch recipe installs packages from a dated Arch Linux Archive snapshot, set in one variable in `build.sh`.

The Arch initramfs hook fetches `${archiso_http_srv}${archisobasedir}/x86_64/airootfs.sfs`. With `archiso_http_srv={base_url}../` and `archisobasedir=.`, curl resolves the `..` and `.` parts to the flat arch directory. That is why `kernel-args` for Arch stays on one line with those values.

## Upload
Upload comes through the images page or the API. See [the operator guide](../docs/worker-images.md).
