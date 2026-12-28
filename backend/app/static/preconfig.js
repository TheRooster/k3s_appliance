"use strict";
// The pre-config form of a worker, on the nodes page and the node page. The page script defines poolList, the pool
// rows from GET /api/pools, and load(), which reads the page data again after a save.
let editing = null;

// A device is named by what survives a reboot. The order matches pools.disk_id on the server: a filesystem UUID, a
// partition GUID, an LVM volume name, a RAID array UUID, a disk serial or a disk WWN.
function diskId(d) {
  return d.uuid ? "uuid:" + d.uuid : d.partuuid ? "partuuid:" + d.partuuid : d.lv ? "lv:" + d.lv : d.md_uuid ? "md:" + d.md_uuid
    : d.serial ? "serial:" + d.serial : d.wwn ? "wwn:" + d.wwn : null;
}
const MEMBER_TYPES = ["linux_raid_member", "LVM2_member", "crypto_LUKS", "zfs_member", "isw_raid_member", "ddf_raid_member"];
const KIND_NAMES = { disk: "disk", partition: "partition", lvm: "LVM volume", raid: "RAID array" };

// Why a device cannot be mounted, or "" when it can. The server refuses the same devices.
function diskProblem(d) {
  if (d.ptable) return "has partitions: mount one of them";
  if (d.held) return "is part of another device";
  if (MEMBER_TYPES.includes(d.fstype)) return "is a " + d.fstype;
  return "";
}

function diskLabel(d) {
  const id = diskId(d), bad = diskProblem(d);
  return (d.parent ? "\u00a0\u00a0" : "") + d.name + " (" + (KIND_NAMES[d.kind] || "disk") + ") " +
    (d.size_bytes ? (d.size_bytes / 2 ** 30).toFixed(d.size_bytes < 2 ** 30 ? 2 : 0) + " GiB " : "") +
    ((d.kind || "disk") === "disk" ? (d.rotational === false ? "SSD " : d.rotational === true ? "HDD " : "") : "") +
    (d.fstype && !MEMBER_TYPES.includes(d.fstype) ? d.fstype + " " : !bad && id ? "no filesystem, it is formatted " : "") +
    (bad ? bad : id ? id : "(no UUID, GUID, name or serial: cannot be named)");
}

function diskSelect(value) {
  const s = document.createElement("select"); s.name = "disk"; s.required = true;
  const first = document.createElement("option"); first.value = ""; first.textContent = "choose a disk"; s.append(first);
  for (const d of ((editing.hw_facts || {}).disks || [])) {
    const o = document.createElement("option"), id = diskId(d);
    o.value = id || ""; o.disabled = !id || !!diskProblem(d);
    o.textContent = diskLabel(d);
    s.append(o);
  }
  s.value = value || "";
  return s;
}

function mountRow(disk, point, fs) {
  const row = document.createElement("div"); row.className = "mount";
  const p = document.createElement("input"); p.name = "mountpoint"; p.value = point || ""; p.placeholder = "/var/lib/data"; p.required = true;
  const s = document.createElement("select"); s.name = "fstype";
  for (const f of ["ext4", "xfs"]) { const o = document.createElement("option"); o.value = o.textContent = f; s.append(o); }
  s.value = fs || "ext4";
  row.append(diskSelect(disk), p, s, btn("Remove", "", () => row.remove()));
  return row;
}

function fillMounts(mounts) {
  const box = $("mounts"); box.replaceChildren();
  mounts.forEach((m) => box.append(mountRow(m.disk, m.mountpoint, m.fstype)));
  const add = btn("Add mount", "", () => box.insertBefore(mountRow(), add));
  box.append(add);
}

// The pool's template suggests a mount for each entry. Every suggestion can be changed or removed.
async function suggest(pool) {
  if (!pool) return;
  try {
    const r = await api("GET", "/api/nodes/" + editing.node_id + "/suggest-mounts?pool=" + encodeURIComponent(pool));
    fillMounts(r.mounts);
    const missing = r.mounts.filter((m) => !m.disk).map((m) => m.mountpoint);
    $("pre-note").textContent = r.mounts.length ? "Mounts suggested from pool " + pool + ". Change them as needed." +
      (missing.length ? " No disk fits: " + missing.join(", ") + "." : "") : "";
  } catch (e) { say(e.message, "err"); }
}

function openForm(n) {
  editing = n; $("pre").hidden = false; $("pre-name").textContent = nodeName(n);
  $("pre-host").value = n.hostname || ""; $("pre-host").disabled = n.status !== "pre_config";
  const sel = $("pre-pool"); sel.replaceChildren();
  for (const name of ["", ...poolList.map((p) => p.name)]) { const o = document.createElement("option"); o.value = name; o.textContent = name || "choose a pool"; sel.append(o); }
  const first = waiting(n), hits = n.pool_matches || [];
  // One matching pool is preselected. None means the default pool. Several mean the operator chooses.
  sel.value = first ? (hits.length === 1 ? hits[0] : hits.length === 0 ? "kube" : "") : n.pool;
  $("pre-note").textContent = first && hits.length > 1 ? "Several pools match this hardware: " + hits.join(", ") + ". Choose one." :
    first && hits.length === 1 ? "The hardware matches pool " + hits[0] + "." : "";
  nameHint();
  fillMounts((n.pre_config && n.pre_config.mounts) || []);
  if (!n.pre_config) suggest(sel.value);
  $("pre").scrollIntoView({ block: "nearest" });
}
function nameHint() { $("pre-host").placeholder = "empty: the next " + ($("pre-pool").value || "pool") + "-N"; }
$("pre-pool").onchange = (ev) => { nameHint(); suggest(ev.target.value); };

$("pre").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const mounts = [...$("mounts").querySelectorAll("div.mount")].map((r) => ({
    disk: r.querySelector("[name=disk]").value,
    mountpoint: r.querySelector("[name=mountpoint]").value.trim(),
    fstype: r.querySelector("[name=fstype]").value }));
  try {
    await api("PUT", "/api/nodes/" + editing.node_id + "/pre-config",
              { pool: ev.target.pool.value, hostname: ev.target.hostname.value.trim(), mounts });
    $("pre").hidden = true; say("Pre-config saved", "ok"); await load();
  } catch (e) { say(e.message, "err"); }
};
$("cancel").onclick = () => { $("pre").hidden = true; };

