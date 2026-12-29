#!/usr/bin/env bash
# QEMU test environment. Runs on an arm64 Mac (HVF) or on Linux (KVM), aarch64 or x86_64. host.sh detects the host.
#   admin  : Debian 12 VM of the host architecture, NIC 1 external, NIC 2 internal
#   worker : diskless VM, one NIC on the internal network, PXE boot only. Default: the host architecture.
# Admin VMs and workers share one internal segment that the host has no address on. On the Mac it is a VDE switch
# and the external segment is macOS vmnet through socket_vmnet (one root service, started once:
# sudo brew services start socket_vmnet). On Linux both are bridges that sudo testenv/host-setup.sh makes once.
# Every admin VM gets a fixed external address 192.168.105.1N, and the host reaches the VMs and the VIP directly.
# Usage: testenv.sh up | worker | ssh [cmd...] | status | down | destroy | doctor
#   ADMIN=2 (or 3) selects a further admin VM for up and ssh: own disk, hostname admin2,
#   external address 192.168.105.12. WORKER_MAC sets the worker MAC, WORKER=2 runs a second worker beside the first.
#   WORKER_ARCH=aarch64 or x86_64 picks the worker architecture. One that differs from the host needs EMULATE=1.
#   WORKER_FW=efi boots an x86_64 worker with UEFI firmware in place of SeaBIOS. On the Mac, Homebrew's x86 edk2
#   has no PXE, so it uses Debian's OVMF (package ovmf) from OVMF_DIR (default .state/ovmf).
#   WORKER_DISK=N gives the worker N blank 1 GiB data disks with the serials TESTDISK1 to TESTDISKN.
#   An aarch64 worker starts an arm64 iPXE EFI binary from a FAT disk (WORKER_EFI_APP, default .state/ipxe-arm64.efi),
#   because the Homebrew arm64 edk2 has no network stack.
#   doctor lists what the host lacks.
# shellcheck disable=SC2054  # commas separate QEMU option values, not array elements
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
STATE="$HERE/.state"
. "$HERE/host.sh"
# ADMIN_IMAGE picks the cloud image of a new admin VM: debian (Debian 12), ubuntu (24.04) or rocky (9).
# Admin VMs always run the host architecture.
ADMIN_IMAGE="${ADMIN_IMAGE:-debian}"
case "$HOST_ARCH" in aarch64) DEB=arm64 RPM=aarch64 SUFFIX="" ;; x86_64) DEB=amd64 RPM=x86_64 SUFFIX="-x86_64" ;;
  *) echo "no admin cloud image for $HOST_ARCH" >&2; exit 2 ;; esac
case "$ADMIN_IMAGE" in
  debian) IMG_URL="https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-$DEB.qcow2"; BASE=base$SUFFIX.qcow2 ;;
  ubuntu) IMG_URL="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-$DEB.img"; BASE=base-ubuntu$SUFFIX.qcow2 ;;
  rocky) IMG_URL="https://dl.rockylinux.org/pub/rocky/9/images/$RPM/Rocky-9-GenericCloud-Base.latest.$RPM.qcow2"; BASE=base-rocky$SUFFIX.qcow2 ;;
  *) echo "ADMIN_IMAGE must be debian, ubuntu or rocky" >&2; exit 2 ;;
esac
# macOS delivers no multicast over loopback, so the internal segment on the Mac is a VDE switch (no root).
VDE_SOCK="$STATE/internal.vde"
# ADMIN=1 keeps the original state names (admin.qcow2, admin.pid) so existing state still works.
ADMIN="${ADMIN:-1}"
case "$ADMIN" in 1) VM="admin" ;; [2-9]) VM="admin$ADMIN" ;; *) echo "ADMIN must be 1 to 9" >&2; exit 2 ;; esac
WORKER_NAME="worker${WORKER:-}"
VMNET_SOCK="${VMNET_SOCK:-/opt/homebrew/var/run/socket_vmnet}"
VMNET_CLIENT="${VMNET_CLIENT:-/opt/homebrew/opt/socket_vmnet/bin/socket_vmnet_client}"
EXT_NET=192.168.105   # socket_vmnet default and the Linux bridge: gateway and DNS .1
ADMIN_IP="$EXT_NET.$((10 + ADMIN))"
# shellcheck disable=SC2034  # The shared external address of the install configs, high to avoid DHCP leases. The
# tests write it into their configs as text.
EXTERNAL_VIP="$EXT_NET.250"
ADMIN_MEM="${ADMIN_MEM:-4096}" ADMIN_CPUS=2 ADMIN_DISK=20G WORKER_MEM="${WORKER_MEM:-2048}" WORKER_CPUS=2

# vde_up: start the internal switch once. Every VM connects to it.
vde_up() {
  running vde && return 0
  vde_switch -s "$VDE_SOCK" -d -p "$STATE/vde.pid" -M "$STATE/vde.mgmt"
  for _ in $(seq 20); do [ -e "$VDE_SOCK/ctl" ] && return 0; sleep 0.2; done
  echo "vde_switch did not start" >&2; return 1
}

vde_down() {
  running vde || { rm -f "$STATE/vde.pid"; return 0; }
  kill "$(cat "$STATE/vde.pid")" 2>/dev/null || true
  rm -f "$STATE/vde.pid"
  echo "internal switch stopped"
}

bridge_ok() { ip link show "$1" >/dev/null 2>&1 || { echo "no bridge $1: run sudo $HERE/host-setup.sh" >&2; return 1; }; }

# int_net: INT_NETDEV becomes the QEMU arguments of the internal network.
int_net() {
  if [ "$HOST_OS" = darwin ]; then vde_up; INT_NETDEV=(-netdev "vde,id=int,sock=$VDE_SOCK")
  else bridge_ok "$INT_BRIDGE"; INT_NETDEV=(-netdev "bridge,id=int,br=$INT_BRIDGE"); fi
}

# ext_net: EXT_NETDEV becomes the QEMU arguments of the external network. On the Mac, socket_vmnet_client connects
# to the vmnet service and hands QEMU the connection as fd 3.
ext_net() {
  if [ "$HOST_OS" = darwin ]; then
    [ -S "$VMNET_SOCK" ] || { echo "no socket_vmnet at $VMNET_SOCK, run: sudo brew services start socket_vmnet" >&2; return 1; }
    QEMU_WRAP=("$VMNET_CLIENT" "$VMNET_SOCK"); EXT_NETDEV=(-netdev socket,id=ext,fd=3)
  else bridge_ok "$EXT_BRIDGE"; EXT_NETDEV=(-netdev "bridge,id=ext,br=$EXT_BRIDGE"); fi
}

ssh_opts=(-i "$STATE/id_ed25519" -o StrictHostKeyChecking=no
          -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR)

QEMU_WRAP=()

running() { [ -f "$STATE/$1.pid" ] && kill -0 "$(cat "$STATE/$1.pid")" 2>/dev/null; }

stop_vm() {
  running "$1" || { rm -f "$STATE/$1.pid"; return 0; }
  local pid; pid="$(cat "$STATE/$1.pid")"
  # ACPI powerdown lets the guest flush its disk. A plain kill corrupted the admin disk once.
  echo system_powerdown | nc -U -w 2 "$STATE/$1.mon" >/dev/null 2>&1 || true
  for _ in $(seq 60); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  kill "$pid" 2>/dev/null || true
  kill -9 "$pid" 2>/dev/null || true
  rm -f "$STATE/$1.pid"
  echo "$1 stopped"
}

# start_vm NAME MEM CPUS -- extra qemu args: an admin VM of the host architecture. aarch64 boots UEFI, x86_64
# boots the cloud image with SeaBIOS.
start_vm() {
  local name="$1" mem="$2" cpus="$3"; shift 4
  running "$name" && { echo "$name already running"; return 0; }
  vm_arch "$HOST_ARCH"
  local fw=()
  if [ "$HOST_ARCH" = aarch64 ]; then
    uefi_fw aarch64
    [ -f "$STATE/$name-vars.fd" ] || cp "$FW_VARS" "$STATE/$name-vars.fd"
    fw=(-drive if=pflash,format=raw,readonly=on,file="$FW_CODE" -drive if=pflash,format=raw,file="$STATE/$name-vars.fd")
  else
    fw=(-vga none)   # frees PCI slot 1 for the external NIC
  fi
  ${QEMU_WRAP[@]+"${QEMU_WRAP[@]}"} "$QEMU" -machine "$MACHINE" -accel "$ACCEL" ${CPU_ARGS[@]+"${CPU_ARGS[@]}"} \
    -m "$mem" -smp "$cpus" "${fw[@]}" \
    -display none -serial "file:$STATE/$name.log" \
    -monitor "unix:$STATE/$name.mon,server,nowait" \
    -daemonize -pidfile "$STATE/$name.pid" "$@"
  echo "$name started ($HOST_ARCH on $ACCEL, serial log: $STATE/$name.log)"
}

# Every VM that up or worker can start.
stop_all() {
  local v
  for v in worker9 worker8 worker7 worker6 worker5 worker4 worker3 worker2 worker \
           admin9 admin8 admin7 admin6 admin5 admin4 admin3 admin2 admin; do stop_vm "$v"; done
  [ "$HOST_OS" = darwin ] && vde_down
  return 0
}

# verify_image FILE: compare the download with the checksum the distribution publishes beside it.
verify_image() {
  local name="${IMG_URL##*/}" dir="${IMG_URL%/*}" want bits
  case "$ADMIN_IMAGE" in
    debian) bits=512; want="$(curl -fsSL "$dir/SHA512SUMS" | awk -v f="$name" '$2 == f { print $1 }')" ;;
    ubuntu) bits=256; want="$(curl -fsSL "$dir/SHA256SUMS" | awk -v f="*$name" '$2 == f { print $1 }')" ;;
    rocky) bits=256; want="$(curl -fsSL "$IMG_URL.CHECKSUM" | awk '/^SHA256/ { print $NF }')" ;;
  esac
  [ -n "$want" ] || { echo "no published checksum for $name" >&2; return 1; }
  [ "$(sha_sum "$bits" "$1")" = "$want" ] || { echo "checksum of $name does not match" >&2; return 1; }
}

# make_iso DIR ISO: the cloud-init seed with the volume label cidata.
make_iso() {
  local tool; tool="$(iso_tool)" || { echo "no tool for the seed ISO. $(install_hint)" >&2; return 1; }
  case "$tool" in
    hdiutil) hdiutil makehybrid -quiet -iso -joliet -default-volume-name cidata -o "$2" "$1" ;;
    xorriso) xorriso -as mkisofs -quiet -o "$2" -V cidata -J -r "$1" ;;
    *) "$tool" -quiet -o "$2" -V cidata -J -r "$1" ;;
  esac
}

cmd_up() {
  mkdir -p "$STATE"
  # Download to a .part file, resume on a dropped connection, and rename only when complete.
  [ -f "$STATE/$BASE" ] || {
    # The mirror drops long transfers. Each attempt resumes from the .part file, up to 200 attempts.
    done_dl=0
    for _ in $(seq 200); do
      curl -fL -sS -C - -o "$STATE/$BASE.part" "$IMG_URL" && { done_dl=1; break; }
      sleep 2
    done
    [ "$done_dl" -eq 1 ] || { echo "image download failed" >&2; exit 1; }
    verify_image "$STATE/$BASE.part" || { rm -f "$STATE/$BASE.part"; exit 1; }
    mv "$STATE/$BASE.part" "$STATE/$BASE"
  }
  [ -f "$STATE/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -f "$STATE/id_ed25519"
  local seed="$STATE/$VM-seed" iso="$STATE/$VM-seed.iso"
  [ "$VM" = admin ] && { seed="$STATE/seed"; iso="$STATE/seed.iso"; }
  if [ ! -f "$STATE/$VM.qcow2" ]; then
    qemu-img create -q -f qcow2 -b "$BASE" -F qcow2 "$STATE/$VM.qcow2" "$ADMIN_DISK"
    mkdir -p "$seed"
    printf 'instance-id: k8s-admin%s\nlocal-hostname: admin%s\n' "$ADMIN" "$ADMIN" > "$seed/meta-data"
    # Fixed external address. The internal NIC stays unconfigured: install.sh assigns it.
    cat > "$seed/network-config" <<NET
version: 2
ethernets:
  ext:
    match: { macaddress: "52:54:00:00:01:0$ADMIN" }
$([ "$ADMIN_IMAGE" = rocky ] || echo '    set-name: enp0s1')
    addresses: [$ADMIN_IP/24]
    routes: [{ to: 0.0.0.0/0, via: $EXT_NET.1 }]
    nameservers: { addresses: [$EXT_NET.1] }
NET
    cat > "$seed/user-data" <<UD
#cloud-config
users:
  - name: admin
$([ "$ADMIN_IMAGE" = ubuntu ] && echo '    primary_group: admin')
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    ssh_authorized_keys:
      - $(cat "$STATE/id_ed25519.pub")
UD
    rm -f "$iso"
    make_iso "$seed" "$iso"
  fi
  int_net; ext_net
  local devs=()
  if [ "$HOST_ARCH" = x86_64 ]; then
    # Fixed PCI slots, so the NICs are enp0s1 (external) and enp0s2 (internal) as on the aarch64 virt machine.
    devs=(-drive if=none,id=disk,format=qcow2,file="$STATE/$VM.qcow2" -device virtio-blk-pci,drive=disk,addr=0x4
          -drive if=none,id=seed,format=raw,readonly=on,file="$iso" -device virtio-blk-pci,drive=seed,addr=0x5
          "${EXT_NETDEV[@]}" -device "virtio-net-pci,netdev=ext,mac=52:54:00:00:01:0$ADMIN,romfile=,addr=0x1"
          "${INT_NETDEV[@]}" -device "virtio-net-pci,netdev=int,mac=52:54:00:00:02:0$ADMIN,romfile=,addr=0x2")
  else
    devs=(-drive if=virtio,format=qcow2,file="$STATE/$VM.qcow2"
          -drive if=virtio,format=raw,media=cdrom,readonly=on,file="$iso"
          "${EXT_NETDEV[@]}" -device "virtio-net-pci,netdev=ext,mac=52:54:00:00:01:0$ADMIN,romfile="
          "${INT_NETDEV[@]}" -device "virtio-net-pci,netdev=int,mac=52:54:00:00:02:0$ADMIN,romfile=")
  fi
  start_vm "$VM" "$ADMIN_MEM" "$ADMIN_CPUS" -- "${devs[@]}"
  echo "waiting for ssh on $ADMIN_IP"
  for _ in $(seq 90); do
    ssh "${ssh_opts[@]}" -o ConnectTimeout=2 "admin@$ADMIN_IP" true 2>/dev/null && { echo "$VM ready: ADMIN=$ADMIN $0 ssh"; return 0; }
    sleep 2
  done
  echo "ssh timeout, see $STATE/$VM.log" >&2; return 1
}

cmd_worker() {
  mkdir -p "$STATE"
  running "$WORKER_NAME" && { echo "$WORKER_NAME already running"; return 0; }
  local arch="${WORKER_ARCH:-$HOST_ARCH}"
  vm_arch "$arch"
  int_net
  local mac="${WORKER_MAC:-52:54:00:00:03:01}" common
  common=(-machine "$MACHINE" -accel "$ACCEL" ${CPU_ARGS[@]+"${CPU_ARGS[@]}"}
          -m "$WORKER_MEM" -smp "$WORKER_CPUS" -display none -serial "file:$STATE/$WORKER_NAME.log"
          -monitor "unix:$STATE/$WORKER_NAME.mon,server,nowait" -daemonize -pidfile "$STATE/$WORKER_NAME.pid"
          "${INT_NETDEV[@]}")
  local disk=()
  if [ -n "${WORKER_DISK:-}" ]; then
    # WORKER_DISK=N gives N blank 1 GiB data disks with the serials TESTDISK1 to TESTDISKN. The first image keeps the
    # name that earlier tests used.
    local i img
    for i in $(seq "$WORKER_DISK"); do
      img="$STATE/$WORKER_NAME-data.qcow2"; [ "$i" = 1 ] || img="$STATE/$WORKER_NAME-data$i.qcow2"
      [ -f "$img" ] || qemu-img create -q -f qcow2 "$img" 1G
      disk+=(-drive "if=none,id=data$i,format=qcow2,file=$img" -device "virtio-blk-pci,drive=data$i,serial=TESTDISK$i")
    done
  fi
  if [ "$arch" = aarch64 ]; then
    local app="${WORKER_EFI_APP:-$STATE/ipxe-arm64.efi}"
    [ -f "$app" ] || { echo "no arm64 iPXE EFI binary at $app. Copy /var/lib/k8s-appliance/ipxe/ipxe-arm64.efi from an admin node, or set WORKER_EFI_APP" >&2; return 1; }
    uefi_fw aarch64
    local efi="$STATE/$WORKER_NAME-efi"
    mkdir -p "$efi/EFI/BOOT"; cp "$app" "$efi/EFI/BOOT/BOOTAA64.EFI"
    [ -f "$STATE/$WORKER_NAME-vars.fd" ] || cp "$FW_VARS" "$STATE/$WORKER_NAME-vars.fd"
    "$QEMU" "${common[@]}" \
      -drive if=pflash,format=raw,readonly=on,file="$FW_CODE" \
      -drive if=pflash,format=raw,file="$STATE/$WORKER_NAME-vars.fd" \
      ${disk[@]+"${disk[@]}"} \
      -device virtio-net-pci,netdev=int,mac="$mac",romfile= \
      -device virtio-gpu-pci \
      -drive if=none,id=efi,format=raw,readonly=on,file="fat:$efi" -device virtio-blk-pci,drive=efi,bootindex=0
    # The FAT disk comes after the data disks, so Linux names them vda, vdb, ... as on an x86_64 worker. bootindex
    # keeps it first for the firmware. virtio-gpu-pci is the PCI display adapter (class 0300) that q35 gives an
    # x86_64 worker, for the GPU facts.
    echo "$WORKER_NAME started (aarch64 on $ACCEL, iPXE from a FAT disk, serial log: $STATE/$WORKER_NAME.log)"
  elif [ "${WORKER_FW:-bios}" = efi ]; then
    uefi_fw x86_64
    [ -f "$STATE/$WORKER_NAME-x86-vars.fd" ] || cp "$FW_VARS" "$STATE/$WORKER_NAME-x86-vars.fd"
    "$QEMU" "${common[@]}" \
      -drive if=pflash,format=raw,readonly=on,file="$FW_CODE" \
      -drive if=pflash,format=raw,file="$STATE/$WORKER_NAME-x86-vars.fd" \
      -boot n ${disk[@]+"${disk[@]}"} -device virtio-net-pci,netdev=int,mac="$mac"
    echo "$WORKER_NAME started (x86_64 on $ACCEL, UEFI PXE boot, serial log: $STATE/$WORKER_NAME.log)"
  else
    # SeaBIOS and QEMU's iPXE ROM.
    "$QEMU" "${common[@]}" -boot n ${disk[@]+"${disk[@]}"} -device virtio-net-pci,netdev=int,mac="$mac"
    echo "$WORKER_NAME started (x86_64 on $ACCEL, PXE boot, serial log: $STATE/$WORKER_NAME.log)"
  fi
}

# doctor: one line per need. MISSING lines block the tests, "missing" lines only the tests named on them.
cmd_doctor() {
  local miss=0 t other gib
  ok() { printf 'ok       %s\n' "$1"; }
  no() { printf 'MISSING  %s\n' "$1"; miss=1; }
  opt() { printf 'missing  %s (needed for %s)\n' "$1" "$2"; }
  echo "host: $HOST_OS $HOST_ARCH ($HOST_FAMILY)"
  for t in "qemu-system-$HOST_ARCH" qemu-img ssh ssh-keygen curl nc python3; do
    if command -v "$t" >/dev/null; then ok "$t"; else no "$t"; fi
  done
  # nc -h exits non-zero on some builds, and BSD nc lists -U inside a cluster such as [-46DUuvz].
  t="$(nc -h 2>&1 || true)"
  if echo "$t" | grep -qE -- '-U|\[-[0-9A-Za-z]*U'; then ok "nc with unix sockets (-U)"; else no "nc with unix sockets (-U)"; fi
  if t="$(iso_tool)"; then ok "seed ISO tool $t"; else no "seed ISO tool (xorriso, genisoimage or mkisofs)"; fi
  if [ "$HOST_ARCH" = aarch64 ]; then other=x86_64; else other=aarch64; fi
  if command -v "qemu-system-$other" >/dev/null; then ok "qemu-system-$other"; else opt "qemu-system-$other" "EMULATE=1"; fi
  if uefi_fw aarch64 2>/dev/null; then ok "aarch64 UEFI firmware $FW_CODE"
  elif [ "$HOST_ARCH" = aarch64 ]; then no "aarch64 UEFI firmware"; else opt "aarch64 UEFI firmware" "EMULATE=1"; fi
  if uefi_fw x86_64 2>/dev/null; then ok "x86_64 UEFI firmware $FW_CODE"; else opt "x86_64 UEFI firmware" "WORKER_FW=efi"; fi
  if [ "$HOST_OS" = darwin ]; then
    if [ -S "$VMNET_SOCK" ]; then ok "socket_vmnet at $VMNET_SOCK"; else no "socket_vmnet (sudo brew services start socket_vmnet)"; fi
    if command -v vde_switch >/dev/null; then ok vde_switch; else no vde_switch; fi
  else
    if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then ok "/dev/kvm"; else no "/dev/kvm access (add the user to the kvm group, then log in again)"; fi
    for t in "$EXT_BRIDGE" "$INT_BRIDGE"; do
      if ip link show "$t" >/dev/null 2>&1 && grep -qsx "allow $t" /etc/qemu/bridge.conf /etc/qemu-kvm/bridge.conf; then ok "bridge $t"
      else no "bridge $t (sudo $HERE/host-setup.sh)"; fi
    done
  fi
  if command -v docker >/dev/null || command -v podman >/dev/null; then ok "docker or podman"
  else opt "docker or podman" "image builds"; fi
  if [ "$HOST_OS" = darwin ]; then gib=$(( $(sysctl -n hw.memsize) / 1073741824 ))
  else gib=$(( $(awk '/^MemTotal:/ { print $2 }' /proc/meminfo) / 1048576 )); fi
  echo "memory: $gib GiB. 3 admin nodes and a worker need about 12.3 GB, 4 admin nodes and a worker about 15 GB."
  [ "$miss" = 0 ] || { install_hint; return 1; }
}

# shellcheck disable=SC2029  # ssh runs its command on the VM, as one string.
case "${1:-}" in
  up) cmd_up ;;
  worker) cmd_worker ;;
  ssh) shift; ssh "${ssh_opts[@]}" "admin@$ADMIN_IP" "$@" ;;
  status) for v in admin admin2 admin3 admin4 worker worker2 worker3 worker4 vde; do
            if running $v; then echo "$v running (pid $(cat "$STATE/$v.pid"))"
            elif [ "$v" = admin ] || [ "$v" = worker ]; then echo "$v stopped"; fi
          done ;;
  down) stop_all ;;
  destroy) stop_all; rm -rf "$STATE"; echo "state removed" ;;
  doctor) cmd_doctor ;;
  *) sed -n '2,9p' "$0"; exit 2 ;;
esac
