# Worker images

Every node pool boots one version of one image. The pool `kube` and every new pool start on built-in Alpine,
the newest version that the installer registered. A worker in discovery always boots built-in Alpine. An image
you build must meet the contract in [worker-images/README.md](../worker-images/README.md).

## Build an image

The recipes in `worker-images/recipes/` build Debian 13, Rocky 9 and Arch. Each runs as root on a host or
container of the target architecture and writes `vmlinuz`, `initrd`, the root file and `kernel-args` to one
folder. Each build runs `check-image.sh` before it packs the root, and fails on a missing part.

Debian 13 for arm64, in a container on an arm64 host with Docker:

```
mkdir -p out/debian13-arm64
docker run --rm --privileged -v "$PWD/worker-images:/src:ro" -v "$PWD/out/debian13-arm64:/out" debian:trixie \
  bash -c 'apt-get update -qq && apt-get install -y -qq --no-install-recommends debootstrap squashfs-tools \
  ca-certificates && /src/recipes/debian13/build.sh /out'
```

This build ran in Docker Desktop with 3 GB of memory.

## Upload

1. Open **Images** (`/ui/images/`) and press **Upload image**.
2. Under **Image**, pick the image the files belong to. The upload becomes its next version. Pick **New image…**
   only for a new image, and type its name (lowercase letters, digits and `-`).
3. Paste the line of `kernel-args` into **Kernel arguments**. `{url:ROLE}` becomes the URL of the file with that
   role, and `{base_url}` the URL of the architecture folder.
4. Choose the architecture and one file per role: `kernel`, `initrd` and the root file (role `root` for Debian
   and Rocky). An image can hold several architectures, each with its own extra kernel arguments.
5. Press **Upload**. The browser computes each sha256, then sends the files in 8 MB parts. The admin node checks
   every size and sha256, and the version becomes `ready`.

The other admin nodes copy a ready version within about a minute. The **Admin nodes** column shows the count, for
example `2 of 3`. A failed upload stays in the list as `uploading`: delete it and upload again.

The same steps work over the API: `POST /api/images`, then `PUT /api/images/ID/files/ARCH/ROLE?offset=N` per
part of at most 8 MB, then `POST /api/images/ID/finish`. `testenv/tests/imagetest.sh` shows each call.

## Assign a version to a pool

1. Open **Pools**, edit the pool and pick the version under **Image**. The list holds ready versions only.
2. Save. The appliance refuses the version while a live admin node has no verified copy, and names that node.
   Wait for the copy, then save again.

A running node keeps the version it booted. The pool row then shows how many nodes run an older version, and the
node's page names both versions. The card shows the version the node booted. Press **Reboot** on each node to move it: the node is drained, rebooted
by a job and uncordoned. Reboot one node at a time, so the pool keeps capacity.

To try a version before a whole pool moves, make a test pool with the new version. Move one node into it with
**Edit** on its card, then reboot that node.

## Roll back

Assign the earlier version to the pool, then reboot its nodes. Earlier versions stay on every admin node until
they are deleted.

## Delete a version

Press **Delete** on the version. The appliance refuses while a pool uses the version. It also refuses the newest
built-in Alpine, because discovery boots it. The admin node that served the delete removes its files at once. The
other admin nodes remove theirs an hour later. A node that runs the deleted version keeps running and boots the
pool's version next time.

## Admin nodes and failover

Each admin node serves the files from `/srv/ipxe/images/` at its own internal address. A worker boots from the
admin node whose DHCP server answered it. A newly joined admin node copies every ready version.

With 3 admin nodes, workers still boot their pool's version while one admin node is powered off. With 2 admin
nodes, the survivor has no database quorum, so no worker can get a boot script until the other node is back.

## When something fails

| Symptom | Where to look |
|---|---|
| A version stays at `1 of 3` copies | `journalctl -u k8s-image-sync` on the admin node without a copy |
| A worker does not join after a reboot | The worker console, lines that start with `k8s-appliance` |
| The pool refuses a version | The message names the admin nodes that lack a copy |
| An upload stops | The images page message, then `journalctl -u k8s-admin-backend` |
