"use strict";
let editing = null;

function describePre(p) {
  if (!p) return "not set";
  return p.mounts && p.mounts.length ? p.mounts.map((m) => m.disk + " on " + m.mountpoint).join(", ") : "no mounts";
}

async function loadAdmins() {
  const { nodes, joins, ops } = await api("GET", "/api/admin-nodes");
  const a = $("admins"); a.replaceChildren();
  for (const n of nodes) {
    const tr = document.createElement("tr");
    tr.append(td(n.hostname), td(n.internal_ip, "mono"), td(n.vrrp_priority), td(n.fingerprint, "mono fp"), when(n.joined_at));
    const act = td("", "acts");
    act.append(btn("Remove", "", () => removeAdmin(n), nodes.length < 2),
               btn("Remove dead node", "danger", () => forceRemoveAdmin(n), nodes.length < 2));
    tr.append(act); a.append(tr);
  }
  finish(a, "No admin node.");
  const o = $("admin-ops"); o.replaceChildren();
  for (const r of ops) {
    const tr = document.createElement("tr");
    tr.append(td(r.node_id), td(r.force ? "yes" : "no"), td(r.controller || "not taken yet"), tdNode(pill(r.state, stateCls(r.state))),
              td(r.message || r.progress || "", "pre"));
    o.append(tr);
  }
  finish(o, "None in the last 24 hours.");
  const j = $("joins"); j.replaceChildren();
  for (const r of joins) {
    const tr = document.createElement("tr");
    const expired = r.expired && ["issued", "requested"].includes(r.state);
    tr.append(td(r.address, "mono"), tdNode(pill(r.state + (expired ? " (expired)" : ""), expired ? "m" : stateCls(r.state))),
              td(r.hostname || ""), td(r.fingerprint || "", "mono fp"), td(r.message || r.progress || "", "pre"));
    const act = td("", "acts");
    if (r.state === "requested" && !r.expired) act.append(btn("Confirm", "primary", () => confirmJoin(r)));
    if (r.state === "failed" && r.hostname) {
      act.append(btn("Clean up", "", () => cleanupJoin(r, false)), btn("Clean up (node is gone)", "danger", () => cleanupJoin(r, true)));
    }
    tr.append(act); j.append(tr);
  }
  finish(j, "None in the last 24 hours.");
}

async function removeAdmin(n) {
  say("");
  if (!confirm("Remove admin node " + n.hostname + " (" + n.internal_ip + ")?\nThe VIPs and the database leader move away, " +
               "the node leaves etcd, Patroni and k3s, and its services, secrets and cluster data are deleted. " +
               "It can join again later with a new join command.")) return;
  try { await api("POST", "/api/admin-nodes/" + encodeURIComponent(n.node_id) + "/remove", { force: false }); say("Removal of " + n.hostname + " queued", "ok"); await loadAdmins(); }
  catch (e) { say(e.message, "err"); }
}

async function cleanupJoin(r, force) {
  say("");
  const body = { force };
  if (force) {
    const want = r.hostname + " is powered off";
    const typed = prompt("Cleanup of the failed join of " + r.hostname + " without the node: it leaves etcd and k3s. " +
                         "Power it off first, then type: " + want);
    if (typed === null) return;
    if (typed !== want) { say("Not cleaned up: the text must be exactly \"" + want + "\"", "err"); return; }
    body.confirm = typed;
  } else if (!confirm("Clean up the failed join of " + r.hostname + " at " + r.address + "?\nThe node leaves etcd, Patroni " +
                      "and k3s, and its services, secrets and cluster data are deleted. It can join again later.")) return;
  try { await api("POST", "/api/admin-nodes/join/" + r.join_id + "/cleanup", body); say("Cleanup of " + r.hostname + " queued", "ok"); await loadAdmins(); }
  catch (e) { say(e.message, "err"); }
}

async function forceRemoveAdmin(n) {
  say("");
  const want = n.hostname + " is powered off";
  const typed = prompt("Forced removal of " + n.hostname + ". Nothing runs on the node itself: it leaves etcd and k3s, " +
                       "and its records are deleted. A node that is still running could keep a VIP.\n" +
                       "Power it off first, then type: " + want);
  if (typed === null) return;
  if (typed !== want) { say("Not removed: the text must be exactly \"" + want + "\"", "err"); return; }
  try { await api("POST", "/api/admin-nodes/" + encodeURIComponent(n.node_id) + "/remove", { force: true, confirm: typed }); say("Forced removal of " + n.hostname + " queued", "ok"); await loadAdmins(); }
  catch (e) { say(e.message, "err"); }
}

async function confirmJoin(r) {
  say("");
  if (!confirm("Join " + r.hostname + " at " + r.address + "?\nCompare this fingerprint with the one the new node printed:\n" + r.fingerprint)) return;
  try { await api("POST", "/api/admin-nodes/join/" + r.join_id + "/confirm"); say("Join of " + r.hostname + " confirmed", "ok"); await loadAdmins(); }
  catch (e) { say(e.message, "err"); }
}

$("add-admin").onclick = async () => {
  say("");
  try {
    const r = await api("POST", "/api/admin-nodes/join");
    $("join-text").textContent = r.command;
    const d = new Date(r.expires_at); $("join-exp").textContent = isNaN(d) ? r.expires_at : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    $("join-cmd").hidden = false;
    await loadAdmins();
  } catch (e) { say(e.message, "err"); }
};

let poolList = [];

function describePool(rules, mounts) {
  const r = [];
  if (rules.arch) r.push(rules.arch);
  if (rules.min_cpu_cores) r.push(rules.min_cpu_cores + "+ cores");
  if (rules.min_memory_gib) r.push(rules.min_memory_gib + "+ GiB");
  if (rules.min_disks) r.push(rules.min_disks + "+ disks");
  if (rules.mac_prefix) r.push("MAC " + rules.mac_prefix + "*");
  if (rules.vendor_contains) r.push("vendor " + rules.vendor_contains);
  if (rules.model_contains) r.push("model " + rules.model_contains);
  if (rules.discrete_gpu !== undefined) r.push(rules.discrete_gpu ? "discrete GPU" : "no discrete GPU");
  if (rules.gpu_contains) r.push("GPU " + rules.gpu_contains);
  const m = mounts.map((x) => x.mountpoint + (x.ssd === true ? " (SSD)" : x.ssd === false ? " (HDD)" : "") +
    (x.min_size_gib ? " " + x.min_size_gib + "+ GiB" : ""));
  return [r.join(", ") || "never matches by itself", m.join(", ")];
}

async function loadPools() {
  poolList = (await api("GET", "/api/pools")).pools;
  const body = $("pools"); body.replaceChildren();
  for (const p of poolList) {
    const tr = document.createElement("tr"), [rules, mounts] = describePool(p.rules, p.mounts);
    tr.append(td(p.name), td(imageName(p)), td(Object.entries(p.labels).map(([k, v]) => k + "=" + v).join(", "), "mono"),
              td(rules), td(mounts), td(p.nodes));
    const act = td("", "acts");
    act.append(btn("Edit", "", () => openPool(p)), btn("Delete", "danger", () => deletePool(p), p.name === "kube" || p.nodes > 0));
    tr.append(act); body.append(tr);
  }
  finish(body, "No pool.");
  const opts = (blank) => [blank, ...poolList.map((p) => p.name)].map((n) => { const o = document.createElement("option"); o.value = n || ""; o.textContent = n || "choose a pool"; return o; });
  const bulk = $("bulk-pool"), keep = bulk.value;
  bulk.replaceChildren(...opts("")); bulk.value = keep;
}

function poolMountRow(m) {
  const row = document.createElement("div"); row.className = "mount";
  const num = (name, v, ph) => { const i = document.createElement("input"); i.name = name; i.type = "number"; i.min = "0.1"; i.step = "any"; i.placeholder = ph; i.value = v == null ? "" : v; i.size = 8; return i; };
  const point = document.createElement("input"); point.name = "mountpoint"; point.value = m.mountpoint || ""; point.placeholder = "/var/lib/data"; point.required = true;
  const fs = document.createElement("select"); fs.name = "fstype";
  for (const f of ["ext4", "xfs"]) { const o = document.createElement("option"); o.value = o.textContent = f; fs.append(o); }
  fs.value = m.fstype || "ext4";
  const ssd = document.createElement("select"); ssd.name = "ssd";
  for (const [v, t] of [["", "SSD or HDD"], ["true", "SSD only"], ["false", "HDD only"]]) { const o = document.createElement("option"); o.value = v; o.textContent = t; ssd.append(o); }
  ssd.value = m.ssd === true ? "true" : m.ssd === false ? "false" : "";
  row.append(point, fs, num("min_size_gib", m.min_size_gib, "min GiB"), num("max_size_gib", m.max_size_gib, "max GiB"), ssd,
             btn("Remove", "", () => row.remove()));
  return row;
}

function imageName(p) { return p.image ? p.image.name + " version " + p.image.version : "none"; }

let editingPool = null;
function openPool(p) {
  editingPool = p; const f = $("pool-form"); f.hidden = false;
  $("pool-title").textContent = p ? "Pool " + p.name : "New pool";
  f.name.value = p ? p.name : ""; f.name.disabled = !!p;
  $("pool-image").textContent = p ? imageName(p) : "the image of pool kube";
  $("pool-labels").value = p ? Object.entries(p.labels).map(([k, v]) => k + "=" + v).join("\n") : "";
  const rules = p ? p.rules : {};
  for (const k of ["arch", "min_cpu_cores", "min_memory_gib", "min_disks", "mac_prefix", "vendor_contains", "model_contains", "gpu_contains"]) f[k].value = rules[k] == null ? "" : rules[k];
  f.discrete_gpu.value = rules.discrete_gpu === undefined ? "" : String(rules.discrete_gpu);
  const box = $("pool-mounts"); box.replaceChildren();
  (p ? p.mounts : []).forEach((m) => box.append(poolMountRow(m)));
  const add = btn("Add mount", "", () => box.insertBefore(poolMountRow({}), add)); box.append(add);
  f.scrollIntoView({ block: "nearest" });
}
$("add-pool").onclick = () => openPool(null);
$("pool-cancel").onclick = () => { $("pool-form").hidden = true; };

$("pool-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, labels = {};
  for (const line of f.labels.value.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const i = line.indexOf("=");
    if (i < 1) { say("A label line must be key=value: " + line, "err"); return; }
    labels[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  }
  const rules = {};
  for (const k of ["arch", "mac_prefix", "vendor_contains", "model_contains", "gpu_contains"]) if (f[k].value.trim()) rules[k] = f[k].value.trim();
  if (f.discrete_gpu.value) rules.discrete_gpu = f.discrete_gpu.value === "true";
  for (const k of ["min_cpu_cores", "min_memory_gib", "min_disks"]) if (f[k].value !== "") rules[k] = Number(f[k].value);
  const mounts = [...$("pool-mounts").querySelectorAll("div.mount")].map((r) => {
    const m = { mountpoint: r.querySelector("[name=mountpoint]").value.trim(), fstype: r.querySelector("[name=fstype]").value };
    for (const k of ["min_size_gib", "max_size_gib"]) { const v = r.querySelector("[name=" + k + "]").value; if (v !== "") m[k] = Number(v); }
    const ssd = r.querySelector("[name=ssd]").value; if (ssd) m.ssd = ssd === "true";
    return m;
  });
  const body = { labels, rules, mounts };
  try {
    const r = editingPool ? await api("PUT", "/api/pools/" + editingPool.name, body) : await api("POST", "/api/pools", Object.assign({ name: f.name.value.trim() }, body));
    f.hidden = true;
    say("Pool saved" + (r.relabel_queued ? ". " + r.relabel_queued + " running workers will get the new labels." : ""), "ok"); await load();
  } catch (e) { say(e.message, "err"); }
};

async function deletePool(p) {
  say("");
  if (!confirm("Delete pool " + p.name + "?")) return;
  try { await api("DELETE", "/api/pools/" + encodeURIComponent(p.name)); say("Pool " + p.name + " deleted", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

const waiting = (n) => n.status === "pre_config" && !n.pre_config;

// What an operator needs to log in to a worker that waits for pre-config: the command, and the host key to compare.
// The key is new on every boot, so the fingerprint comes from the worker's own report.
function sshCell(n) {
  const c = document.createElement("td"), s = (n.hw_facts || {}).ssh;
  if (n.status !== "pre_config" || !s) return c;
  const line = document.createElement("div");
  if (s.state === "ready") {
    line.className = "mono"; line.textContent = "ssh root@" + n.hw_facts.ip;
    const fp = document.createElement("small"); fp.className = "mono fp"; fp.textContent = "host key " + (s.host_key || "unknown");
    c.append(line, fp);
  } else {
    line.textContent = s.state === "no-keys" ? "no key stored" : "installing" + (s.tools ? "" : " tools");
    c.append(line);
  }
  return c;
}

async function loadKeys() {
  const { keys } = await api("GET", "/api/ssh-keys");
  const body = $("ssh-keys"); body.replaceChildren();
  for (const k of keys) {
    const tr = document.createElement("tr");
    tr.append(td(k.label), td(k.type), td(k.fingerprint, "mono fp"), td(k.created_by), when(k.created_at));
    const act = td("", "acts"); act.append(btn("Delete", "danger", () => deleteKey(k))); tr.append(act); body.append(tr);
  }
  finish(body, "No key stored. Workers that wait for pre-config run no SSH server.");
}

async function deleteKey(k) {
  say("");
  if (!confirm("Delete key " + k.label + "?\nWaiting workers stop accepting it within 30 seconds. Open sessions stay open.")) return;
  try { await api("DELETE", "/api/ssh-keys/" + encodeURIComponent(k.label)); say("Key " + k.label + " deleted", "ok"); await loadKeys(); }
  catch (e) { say(e.message, "err"); }
}

$("add-key").onclick = () => { $("key-form").reset(); $("key-form").hidden = false; $("key-label").focus(); };
$("key-cancel").onclick = () => { $("key-form").hidden = true; };
$("key-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  try {
    await api("POST", "/api/ssh-keys", { label: ev.target.label.value.trim(), key: ev.target.key.value });
    ev.target.hidden = true; say("Key saved. Waiting workers pick it up within 30 seconds.", "ok"); await loadKeys();
  } catch (e) { say(e.message, "err"); }
};

async function load() {
  await loadAdmins();
  await loadKeys();
  await loadPools();
  const { nodes, ops } = await api("GET", "/api/nodes");
  const body = $("nodes"); body.replaceChildren();
  for (const n of nodes) {
    const f = n.hw_facts || {}, tr = document.createElement("tr");
    const [st, sc] = nodeStatus(n), [cl, cc] = clusterState(n);
    const name = td(nodeName(n), n.hostname ? "" : "mono"), mac = document.createElement("small");
    mac.textContent = (n.hostname ? n.current_mac + " " : "") + (n.vendor || ""); name.append(mac);
    const state = tdNode(pill(st, sc)); state.append(pill(cl, cc));
    const seen = when(n.last_seen_at), first = document.createElement("small");
    first.textContent = "found " + when(n.created_at).textContent; seen.append(first);
    const pick = document.createElement("input"); pick.type = "checkbox"; pick.className = "pick"; pick.value = n.node_id; pick.disabled = !waiting(n);
    pick.setAttribute("aria-label", "select " + nodeName(n));
    tr.append(tdNode(pick), name, td(n.pool), td(f.ip || "", "mono"), td(hardware(f), "hw"), sshCell(n), state, td(describePre(n.pre_config)), seen);
    const act = td("", "acts");
    act.append(btn("Pre-config", "", () => openForm(n)), btn("Reboot", "", () => doReboot(n), !n.pre_config),
               btn("Deprovision", "danger", () => deprovision(n)));
    tr.append(act); body.append(tr);
  }
  finish(body, "No worker has been discovered yet. Power on a node set to boot from the network.");
  const o = $("ops"); o.replaceChildren();
  for (const r of ops) {
    const tr = document.createElement("tr");
    tr.append(td({ relabel_worker: "Relabel", reboot_worker: "Reboot" }[r.kind] || "Remove"), td(r.name), tdNode(pill(r.state, stateCls(r.state))), td(r.message || r.progress || "", "pre")); o.append(tr);
  }
  finish(o, "None in the last 24 hours.");
}

$("bulk-assign").onclick = async () => {
  say("");
  const ids = [...document.querySelectorAll("input.pick:checked")].map((c) => c.value), pool = $("bulk-pool").value;
  if (!ids.length || !pool) { say("Select waiting nodes and choose a pool.", "err"); return; }
  try {
    const { results } = await api("POST", "/api/nodes/assign", { node_ids: ids, pool });
    const ok = results.filter((r) => r.assigned), bad = results.filter((r) => !r.assigned);
    say(ok.length + " assigned" + (ok.length ? " (" + ok.map((r) => r.hostname).join(", ") + ")" : "") +
        (bad.length ? ". " + bad.length + " skipped: " + bad.map((r) => r.reason).join("; ") : ""), bad.length ? "err" : "ok");
    await load();
  } catch (e) { say(e.message, "err"); }
};

async function deprovision(n) {
  say("");
  if (!confirm("Deprovision " + nodeName(n) + "?\nThe node is drained and powered off, and its record is deleted. " +
               "Its disks keep their data. If it boots again, it appears as a new node.")) return;
  try { await api("POST", "/api/nodes/" + n.node_id + "/deprovision"); say("Removal of " + nodeName(n) + " queued", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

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
  fillMounts((n.pre_config && n.pre_config.mounts) || []);
  if (!n.pre_config) suggest(sel.value);
  $("pre").scrollIntoView({ block: "nearest" });
}
$("pre-pool").onchange = (ev) => suggest(ev.target.value);

async function doReboot(n) {
  say("");
  try {
    const r = await api("POST", "/api/nodes/" + n.node_id + "/reboot");
    say(r.op_id ? "Reboot of " + nodeName(n) + " queued: drain, reboot, uncordon" : "Reboot sent to " + nodeName(n) + " (" + r.ip + ":" + r.port + ")", "ok");
    if (r.op_id) await load();
  }
  catch (e) { say(e.message, "err"); }
}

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

start(load);
