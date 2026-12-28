#!/usr/bin/env bash
# Build the worker image recipes for the test suite, one at a time, in Docker or Podman containers:
#   testenv/build-images.sh [RECIPE...]   (default: every recipe in worker-images/recipes)
# Output: testenv/.state/images/RECIPE-ARCH with vmlinuz, initrd, the root file and kernel-args, log beside it.
# A recipe builds for the host architecture. With EMULATE=1 it also builds for the other one through --platform,
# which needs qemu-user (Docker Desktop has it). The Arch recipe is x86_64 only. An output newer than its recipe,
# the hook and check-image.sh is kept. FORCE=1 rebuilds. On the Mac, Docker is quit again after the builds if this
# script started it, so the VM tests get the memory back.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/host.sh"
REPO="$(cd "$HERE/.." && pwd)" OUT="$HERE/.state/images"
mkdir -p "$OUT"
if command -v docker >/dev/null; then CT=docker; elif command -v podman >/dev/null; then CT=podman
else echo "no docker or podman. $(install_hint)" >&2; exit 1; fi

started=0
if [ "$HOST_OS" = darwin ] && [ "$CT" = docker ] && ! docker info >/dev/null 2>&1; then
  open -a Docker; started=1
  for _ in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 3; done
fi
quit_docker() { [ "$started" = 1 ] && osascript -e 'quit app "Docker"' >/dev/null 2>&1; return 0; }
trap quit_docker EXIT

# setup RECIPE: the container image and the packages each recipe needs inside it.
setup() {
  case "$1" in
    debian13) echo "debian:trixie|apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends debootstrap squashfs-tools ca-certificates >/dev/null" ;;
    rocky9) echo "rockylinux/rockylinux:9|dnf install -y -q squashfs-tools >/dev/null" ;;
    arch) echo "archlinux:latest|pacman -Sy --noconfirm --needed arch-install-scripts squashfs-tools >/dev/null" ;;
    *) return 1 ;;
  esac
}

# fresh DIR RECIPE: the output is complete and newer than everything the build reads.
fresh() {
  [ "${FORCE:-0}" = 1 ] && return 1
  [ -f "$1/kernel-args" ] && [ -f "$1/vmlinuz" ] && [ -f "$1/initrd" ] || return 1
  [ -z "$(find "$REPO/worker-images/recipes/$2" "$REPO/worker-images/hook" "$REPO/worker-images/check-image.sh" -type f \
            -newer "$1/kernel-args" -print -quit)" ]
}

build() {
  local recipe=$1 arch=$2 dir="$OUT/$1-$2" s image prep platform=()
  s="$(setup "$recipe")" || { echo "no container setup for recipe $recipe" >&2; return 1; }
  image="${s%%|*}" prep="${s#*|}"
  if fresh "$dir" "$recipe"; then echo "keep   $recipe $arch (newer than the recipe)"; return 0; fi
  [ "$arch" = "$HOST_ARCH" ] || platform=(--platform "linux/$([ "$arch" = x86_64 ] && echo amd64 || echo arm64)")
  rm -rf "$dir"; mkdir -p "$dir"
  echo "build  $recipe $arch, log $dir.log"
  local t0=$SECONDS
  if "$CT" run --rm --privileged ${platform[@]+"${platform[@]}"} -v "$REPO/worker-images:/src:ro" -v "$dir:/out" "$image" \
       bash -c "$prep && /src/recipes/$recipe/build.sh /out" > "$dir.log" 2>&1; then
    echo "done   $recipe $arch in $((SECONDS - t0)) s"
  else
    echo "FAIL   $recipe $arch, see $dir.log" >&2; rm -rf "$dir"; return 1
  fi
}

recipes=("$@")
[ ${#recipes[@]} -gt 0 ] || for d in "$REPO"/worker-images/recipes/*/; do recipes+=("$(basename "$d")"); done
for r in "${recipes[@]}"; do
  arches=("$HOST_ARCH")
  [ "${EMULATE:-0}" = 1 ] && arches=(aarch64 x86_64)
  [ "$r" = arch ] && arches=(x86_64)
  for a in "${arches[@]}"; do
    if [ "$a" != "$HOST_ARCH" ] && [ "${EMULATE:-0}" != 1 ]; then echo "skip   $r $a (needs EMULATE=1 on this $HOST_ARCH host)"; continue; fi
    build "$r" "$a"
  done
done
