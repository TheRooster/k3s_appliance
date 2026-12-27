#!/usr/bin/env bash
# QEMU test environment for macOS on Apple Silicon (arm64, HVF).
#   admin  : Debian 12 arm64 VM, NIC 1 external (shared vmnet segment), NIC 2 internal
#   worker : diskless x86_64 VM (TCG), one NIC on the internal network, PXE boot only
# The internal network is one VDE switch that every VM plugs into, so several admin nodes and
# workers share it. The host sees none of its traffic. The external segment is macOS vmnet through
# socket_vmnet (one root service, started once: sudo brew services start socket_vmnet). Every admin
# VM gets a fixed address 192.168.105.1N there, and the host reaches the VMs and the VIP directly.
# Usage: testenv.sh up | worker | ssh [cmd...] | status | down | destroy
#   ADMIN=2 (or 3) selects a further admin VM for up and ssh: own disk, hostname admin2,
#   external address 192.168.105.12. WORKER_MAC sets the worker MAC, WORKER=2 runs a second worker beside the first.
#   WORKER_FW=efi boots the x86_64 worker with UEFI firmware in place of SeaBIOS. Homebrew's x86 edk2
#   has no PXE, so it uses Debian's OVMF (package ovmf) from OVMF_DIR (default .state/ovmf).
#   WORKER_DISK=N gives the worker N blank 1 GiB data disks with the serials TESTDISK1 to TESTDISKN.
#   WORKER_ARCH=aarch64 runs an arm64 worker (HVF). The prebuilt arm64 edk2 has no network stack,
#   so WORKER_EFI_APP names an arm64 iPXE EFI binary that the firmware starts from a FAT disk.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
STATE="$HERE/.state"
# ADMIN_IMAGE picks the cloud image of a new admin VM: debian (Debian 12), ubuntu (24.04) or rocky (9).
ADMIN_IMAGE="${ADMIN_IMAGE:-debian}"
case "$ADMIN_IMAGE" in
  debian) IMG_URL="https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-arm64.qcow2"; BASE=base.qcow2 ;;
  ubuntu) IMG_URL="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-arm64.img"; BASE=base-ubuntu.qcow2 ;;
  rocky) IMG_URL="https://dl.rockylinux.org/pub/rocky/9/images/aarch64/Rocky-9-GenericCloud-Base.latest.aarch64.qcow2"; BASE=base-rocky.qcow2 ;;
  *) echo "ADMIN_IMAGE must be debian, ubuntu or rocky" >&2; exit 2 ;;
esac
FW_DIR="$(dirname "$(command -v qemu-system-aarch64)")/../share/qemu"
# macOS delivers no multicast over loopback, so the internal segment is a VDE switch (no root).
VDE_SOCK="$STATE/internal.vde"
# ADMIN=1 keeps the original state names (admin.qcow2, admin.pid) so existing state still works.
ADMIN="${ADMIN:-1}"
case "$ADMIN" in 1) VM=admin ;; [2-9]) VM="admin$ADMIN" ;; *) echo "ADMIN must be 1 to 9" >&2; exit 2 ;; esac
WORKER_NAME="worker${WORKER:-}"
VMNET_SOCK="${VMNET_SOCK:-/opt/homebrew/var/run/socket_vmnet}"
VMNET_CLIENT="${VMNET_CLIENT:-/opt/homebrew/opt/socket_vmnet/bin/socket_vmnet_client}"
EXT_NET=192.168.105   # socket_vmnet default: gateway and DNS .1, DHCP for the rest
ADMIN_IP="$EXT_NET.$((10 + ADMIN))"
EXTERNAL_VIP="$EXT_NET.250"   # shared external address for the install config, high to avoid DHCP leases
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

# start_vm NAME MEM CPUS -- extra qemu args
start_vm() {
  local name="$1" mem="$2" cpus="$3"; shift 4
  running "$name" && { echo "$name already running"; return 0; }
  [ -f "$STATE/$name-vars.fd" ] || cp "$FW_DIR/edk2-arm-vars.fd" "$STATE/$name-vars.fd"
  ${QEMU_WRAP[@]+"${QEMU_WRAP[@]}"} qemu-system-aarch64 -machine virt -accel hvf -cpu host -m "$mem" -smp "$cpus" \
    -drive if=pflash,format=raw,readonly=on,file="$FW_DIR/edk2-aarch64-code.fd" \
    -drive if=pflash,format=raw,file="$STATE/$name-vars.fd" \
    -display none -serial "file:$STATE/$name.log" \
    -monitor "unix:$STATE/$name.mon,server,nowait" \
    -daemonize -pidfile "$STATE/$name.pid" "$@"
  echo "$name started (serial log: $STATE/$name.log)"
}

# Every VM that up or worker can start.
stop_all() {
  local v
  for v in worker2 worker admin9 admin8 admin7 admin6 admin5 admin4 admin3 admin2 admin; do stop_vm "$v"; done
  vde_down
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
  [ "$(shasum -a "$bits" "$1" | awk '{ print $1 }')" = "$want" ] || { echo "checksum of $name does not match" >&2; return 1; }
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
    hdiutil makehybrid -quiet -iso -joliet -default-volume-name cidata -o "$iso" "$seed"
  fi
  vde_up
  [ -S "$VMNET_SOCK" ] || { echo "no socket_vmnet at $VMNET_SOCK, run: sudo brew services start socket_vmnet" >&2; return 1; }
  # socket_vmnet_client connects to the vmnet service and hands QEMU the connection as fd 3.
  QEMU_WRAP=("$VMNET_CLIENT" "$VMNET_SOCK")
  start_vm "$VM" "$ADMIN_MEM" "$ADMIN_CPUS" -- \
    -drive if=virtio,format=qcow2,file="$STATE/$VM.qcow2" \
    -drive if=virtio,format=raw,media=cdrom,readonly=on,file="$iso" \
    -netdev socket,id=ext,fd=3 \
    -device virtio-net-pci,netdev=ext,mac=52:54:00:00:01:0$ADMIN,romfile= \
    -netdev "vde,id=int,sock=$VDE_SOCK" \
    -device virtio-net-pci,netdev=int,mac=52:54:00:00:02:0$ADMIN,romfile=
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
  vde_up
  local mac="${WORKER_MAC:-52:54:00:00:03:01}" common
  common=(-m "$WORKER_MEM" -smp "$WORKER_CPUS" -display none -serial "file:$STATE/$WORKER_NAME.log"
          -monitor "unix:$STATE/$WORKER_NAME.mon,server,nowait" -daemonize -pidfile "$STATE/$WORKER_NAME.pid"
          -netdev "vde,id=int,sock=$VDE_SOCK")
  local disk=()
  if [ -n "${WORKER_DISK:-}" ]; then
    # WORKER_DISK=N gives N blank 1 GiB data disks with the serials TESTDISK1 to TESTDISKN. The first image keeps the
    # name that earlier tests used.
    local i img
    for i in $(seq "$WORKER_DISK"); do
      img="$STATE/$WORKER_NAME-data.qcow2"; [ "$i" = 1 ] || img="$STATE/$WORKER_NAME-data$i.qcow2"
      [ -f "$img" ] || qemu-img create -q -f qcow2 "$img" 1G
      disk+=(-drive if=none,id=data$i,format=qcow2,file="$img" -device virtio-blk-pci,drive=data$i,serial=TESTDISK$i)
    done
  fi
  if [ "${WORKER_ARCH:-x86_64}" = aarch64 ]; then
    [ -f "${WORKER_EFI_APP:-}" ] || { echo "WORKER_EFI_APP must name an arm64 iPXE EFI binary" >&2; return 1; }
    local efi="$STATE/$WORKER_NAME-efi"
    mkdir -p "$efi/EFI/BOOT"; cp "$WORKER_EFI_APP" "$efi/EFI/BOOT/BOOTAA64.EFI"
    [ -f "$STATE/$WORKER_NAME-vars.fd" ] || cp "$FW_DIR/edk2-arm-vars.fd" "$STATE/$WORKER_NAME-vars.fd"
    qemu-system-aarch64 -machine virt -accel hvf -cpu host "${common[@]}" \
      -drive if=pflash,format=raw,readonly=on,file="$FW_DIR/edk2-aarch64-code.fd" \
      -drive if=pflash,format=raw,file="$STATE/$WORKER_NAME-vars.fd" \
      -drive if=none,id=efi,format=raw,readonly=on,file="fat:$efi" -device virtio-blk-pci,drive=efi \
      ${disk[@]+"${disk[@]}"} \
      -device virtio-net-pci,netdev=int,mac="$mac",romfile=
    echo "$WORKER_NAME started (arm64, iPXE from a FAT disk, serial log: $STATE/$WORKER_NAME.log)"
  elif [ "${WORKER_FW:-bios}" = efi ]; then
    local ovmf="${OVMF_DIR:-$STATE/ovmf}"
    [ -f "$ovmf/OVMF_CODE_4M.fd" ] || { echo "no $ovmf/OVMF_CODE_4M.fd: extract it from Debian's ovmf package" >&2; return 1; }
    [ -f "$STATE/$WORKER_NAME-x86-vars.fd" ] || cp "$ovmf/OVMF_VARS_4M.fd" "$STATE/$WORKER_NAME-x86-vars.fd"
    qemu-system-x86_64 -machine q35 -accel tcg "${common[@]}" \
      -drive if=pflash,format=raw,readonly=on,file="$ovmf/OVMF_CODE_4M.fd" \
      -drive if=pflash,format=raw,file="$STATE/$WORKER_NAME-x86-vars.fd" \
      -boot n ${disk[@]+"${disk[@]}"} -device virtio-net-pci,netdev=int,mac="$mac"
    echo "$WORKER_NAME started (UEFI PXE boot, serial log: $STATE/$WORKER_NAME.log)"
  else
    # x86 under TCG with SeaBIOS and QEMU's iPXE ROM.
    qemu-system-x86_64 -machine q35 -accel tcg "${common[@]}" -boot n ${disk[@]+"${disk[@]}"} \
      -device virtio-net-pci,netdev=int,mac="$mac"
    echo "$WORKER_NAME started (PXE boot, serial log: $STATE/$WORKER_NAME.log)"
  fi
}

case "${1:-}" in
  up) cmd_up ;;
  worker) cmd_worker ;;
  ssh) shift; ssh "${ssh_opts[@]}" "admin@$ADMIN_IP" "$@" ;;
  status) for v in admin admin2 admin3 worker worker2 vde; do
            if running $v; then echo "$v running (pid $(cat "$STATE/$v.pid"))"
            elif [ "$v" = admin ] || [ "$v" = worker ]; then echo "$v stopped"; fi
          done ;;
  down) stop_all ;;
  destroy) stop_all; rm -rf "$STATE"; echo "state removed" ;;
  *) sed -n '2,6p' "$0"; exit 2 ;;
esac
