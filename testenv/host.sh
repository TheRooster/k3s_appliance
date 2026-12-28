# shellcheck shell=bash
# shellcheck disable=SC2034  # the variables are for the scripts that source this file
# Host detection for the test environment. Sourced by testenv.sh, host-setup.sh and tests/lib.sh.
# Sets:
#   HOST_OS      darwin or linux
#   HOST_ARCH    aarch64 or x86_64 (uname -m, with arm64 and amd64 renamed)
#   HOST_FAMILY  macos, debian, fedora, arch, suse or other, from /etc/os-release ID and ID_LIKE
#   EXT_BRIDGE, INT_BRIDGE  the Linux bridges that host-setup.sh makes
# Functions:
#   vm_arch ARCH     sets QEMU, MACHINE, ACCEL and CPU_ARGS for a VM of ARCH. A foreign ARCH needs EMULATE=1.
#   uefi_fw ARCH     sets FW_CODE and FW_VARS to the first UEFI firmware pair found for ARCH.
#   iso_tool         prints the command that makes the cloud-init seed ISO.
#   sha_sum BITS F   prints the sha BITS sum of file F.
#   install_hint     prints the package command for the missing tools on this host.

case "$(uname -s)" in Darwin) HOST_OS=darwin ;; Linux) HOST_OS=linux ;; *) HOST_OS="$(uname -s)" ;; esac
case "$(uname -m)" in arm64 | aarch64) HOST_ARCH=aarch64 ;; x86_64 | amd64) HOST_ARCH=x86_64 ;; *) HOST_ARCH="$(uname -m)" ;; esac
HOST_FAMILY=other
if [ "$HOST_OS" = darwin ]; then
  HOST_FAMILY=macos
elif [ -r /etc/os-release ]; then
  # ID_LIKE names the parent distribution: Ubuntu says debian, Rocky says "rhel centos fedora".
  # shellcheck source=/dev/null
  case " $(. /etc/os-release && echo "${ID:-} ${ID_LIKE:-}") " in
    *" debian "* | *" ubuntu "*) HOST_FAMILY=debian ;;
    *" fedora "* | *" rhel "* | *" centos "*) HOST_FAMILY=fedora ;;
    *" arch "*) HOST_FAMILY=arch ;;
    *" suse "* | *" opensuse "*) HOST_FAMILY=suse ;;
  esac
fi
EXT_BRIDGE="${EXT_BRIDGE:-k8sapp0}" INT_BRIDGE="${INT_BRIDGE:-k8sapp1}"

vm_arch() {
  case "$1" in
    aarch64) QEMU=qemu-system-aarch64 MACHINE=virt ;;
    x86_64) QEMU=qemu-system-x86_64 MACHINE=q35 ;;
    *) echo "unknown architecture $1" >&2; return 1 ;;
  esac
  if [ "$1" = "$HOST_ARCH" ]; then
    case "$HOST_OS" in
      darwin) ACCEL=hvf ;;
      linux) if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then ACCEL=kvm; else ACCEL=tcg; fi ;;
      *) ACCEL=tcg ;;
    esac
  else
    [ "${EMULATE:-0}" = 1 ] || { echo "an $1 VM runs under emulation on this $HOST_ARCH host: set EMULATE=1" >&2; return 1; }
    ACCEL=tcg
  fi
  # The virt machine defaults to a 32-bit CPU under TCG. QEMU's default x86_64 CPU is 64-bit.
  CPU_ARGS=(-cpu host)
  [ "$ACCEL" = tcg ] && { if [ "$1" = aarch64 ]; then CPU_ARGS=(-cpu max); else CPU_ARGS=(); fi; }
  command -v "$QEMU" >/dev/null || { echo "$QEMU not found. $(install_hint)" >&2; return 1; }
}

# Each entry is CODE|VARS. QEMU's own share folder comes first: Homebrew and Arch install edk2 there.
uefi_fw() {
  local share pair
  share="$(dirname "$(command -v "qemu-system-$1" 2>/dev/null || echo /usr/bin/x)")/../share/qemu"
  local -a pairs
  case "$1" in
    aarch64) pairs=("$share/edk2-aarch64-code.fd|$share/edk2-arm-vars.fd"
                    /usr/share/AAVMF/AAVMF_CODE.fd\|/usr/share/AAVMF/AAVMF_VARS.fd
                    /usr/share/edk2/aarch64/QEMU_EFI-pflash.raw\|/usr/share/edk2/aarch64/vars-template-pflash.raw
                    /usr/share/edk2/aarch64/QEMU_CODE.fd\|/usr/share/edk2/aarch64/QEMU_VARS.fd
                    /usr/share/qemu/aavmf-aarch64-code.bin\|/usr/share/qemu/aavmf-aarch64-vars.bin) ;;
    # Homebrew's x86_64 edk2 has no network stack, so the Mac uses Debian's OVMF from OVMF_DIR.
    x86_64) pairs=("${OVMF_DIR:-${STATE:-.}/ovmf}/OVMF_CODE_4M.fd|${OVMF_DIR:-${STATE:-.}/ovmf}/OVMF_VARS_4M.fd"
                   /usr/share/OVMF/OVMF_CODE_4M.fd\|/usr/share/OVMF/OVMF_VARS_4M.fd
                   /usr/share/OVMF/OVMF_CODE.fd\|/usr/share/OVMF/OVMF_VARS.fd
                   /usr/share/edk2/ovmf/OVMF_CODE.fd\|/usr/share/edk2/ovmf/OVMF_VARS.fd
                   /usr/share/edk2/x64/OVMF_CODE.4m.fd\|/usr/share/edk2/x64/OVMF_VARS.4m.fd
                   /usr/share/qemu/ovmf-x86_64-code.bin\|/usr/share/qemu/ovmf-x86_64-vars.bin) ;;
    *) return 1 ;;
  esac
  for pair in "${pairs[@]}"; do
    [ -f "${pair%|*}" ] && [ -f "${pair#*|}" ] && { FW_CODE="${pair%|*}" FW_VARS="${pair#*|}"; return 0; }
  done
  echo "no $1 UEFI firmware found. $(install_hint)" >&2; return 1
}

iso_tool() {
  if [ "$HOST_OS" = darwin ]; then echo hdiutil; return 0; fi
  local t; for t in xorriso genisoimage mkisofs; do command -v $t >/dev/null && { echo $t; return 0; }; done
  return 1
}

sha_sum() {
  if command -v "sha$1sum" >/dev/null; then "sha$1sum" "$2" | awk '{ print $1 }'; else shasum -a "$1" "$2" | awk '{ print $1 }'; fi
}

install_hint() {
  case "$HOST_FAMILY" in
    macos) echo "Install with: brew install qemu socket_vmnet vde" ;;
    debian) echo "Install with: sudo apt-get install qemu-system-arm qemu-system-x86 qemu-utils qemu-efi-aarch64 ovmf xorriso dnsmasq-base netcat-openbsd" ;;
    fedora) echo "Install with: sudo dnf install qemu-kvm qemu-img qemu-system-aarch64 qemu-system-x86 edk2-aarch64 edk2-ovmf xorriso dnsmasq nmap-ncat" ;;
    arch) echo "Install with: sudo pacman -S qemu-full edk2-aarch64 edk2-ovmf libisoburn dnsmasq openbsd-netcat" ;;
    suse) echo "Install with: sudo zypper install qemu-arm qemu-x86 qemu-tools qemu-uefi-aarch64 qemu-ovmf-x86_64 xorriso dnsmasq netcat-openbsd" ;;
    *) echo "Install QEMU for aarch64 and x86_64, its UEFI firmware, xorriso, dnsmasq and an nc with -U." ;;
  esac
}
