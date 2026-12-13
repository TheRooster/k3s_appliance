"use strict";
let editing = null;

function describePre(p) {
  if (!p) return "not set";
  return p.os + (p.mounts && p.mounts.length ? ": " + p.mounts.map((m) => m.disk + " on " + m.mountpoint).join(", ") : "");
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
    tr.append(td(p.name), td(p.os), td(Object.entries(p.labels).map(([k, v]) => k + "=" + v).join(", "), "mono"),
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

let editingPool = null;
function openPool(p) {
  editingPool = p; const f = $("pool-form"); f.hidden = false;
  $("pool-title").textContent = p ? "Pool " + p.name : "New pool";
  f.name.value = p ? p.name : ""; f.name.disabled = !!p; f.os.value = p ? p.os : "alpine";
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
  const body = { os: f.os.value, labels, rules, mounts };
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

// ---- apps
const APP_STATE = { idle: "m", deploying: "a", deployed: "g", failed: "r", deleting: "a" };
const MANIFEST_STATE = { applied: "g", invalid: "r", checking: "a", deleting: "a" };
let editingManifest = null, deletingTarget = null, appTimer = null;

const pending = (a) => a.state === "deploying" || a.state === "deleting" || a.manifests.some((m) => m.state === "checking" || m.state === "deleting");

function stateCell(state, colours, message) {
  const c = tdNode(pill(state, colours[state] || "m"));
  if (message) { const s = document.createElement("small"); s.className = "pre"; s.textContent = message; c.append(s); }
  return c;
}

async function loadApps() {
  const { apps } = await api("GET", "/api/apps");
  const body = $("apps"); body.replaceChildren();
  for (const a of apps) {
    const busy = pending(a), tr = document.createElement("tr"), act = td("", "acts");
    act.append(btn("Deploy", "", () => deployApp(a), busy || !a.manifests.length), btn("Add manifest", "", () => openManifest(a, null), busy),
      btn("Delete", "danger", () => askDelete(a, null), a.state === "deleting"));
    tr.append(td(a.name, "mono"), td(a.pool || "whole cluster"), stateCell(a.state, APP_STATE, a.message), td(a.manifests.length + " manifests"), act); body.append(tr);
    a.manifests.forEach((m, i) => {
      const row = document.createElement("tr"), ma = td("", "acts");
      ma.append(btn("Edit", "", () => openManifest(a, m.name), busy), btn("Up", "", () => moveManifest(a, i, -1), busy || i === 0),
        btn("Down", "", () => moveManifest(a, i, 1), busy || i === a.manifests.length - 1), btn("Delete", "danger", () => askDelete(a, m), m.state === "deleting"));
      row.append(td("\u21b3 " + m.name, "mono"), td(""), stateCell(m.state, MANIFEST_STATE, m.message), td("step " + (i + 1)), ma); body.append(row);
    });
  }
  finish(body, "No app.");
  // Applies, deploys and deletes run in the join service. Look again every 3 seconds until none is pending.
  clearTimeout(appTimer);
  if (apps.some(pending)) appTimer = setTimeout(() => loadApps().catch(() => {}), 3000);
}

function hideForms() { for (const id of ["app-form", "manifest-form", "delete-form"]) $(id).hidden = true; }

$("add-app").onclick = () => {
  hideForms(); const f = $("app-form"), sel = $("app-pool"); f.hidden = false; f.name.value = ""; sel.replaceChildren();
  for (const [value, text] of [["", "whole cluster"], ...poolList.map((p) => [p.name, p.name])]) { const o = document.createElement("option"); o.value = value; o.textContent = text; sel.append(o); }
  f.scrollIntoView({ block: "nearest" });
};
$("app-cancel").onclick = () => { $("app-form").hidden = true; };
$("app-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, name = f.name.value.trim();
  try { await api("POST", "/api/apps", { name, pool: f.pool.value || null }); f.hidden = true; say("App " + name + " created. Add its manifests.", "ok"); await loadApps(); }
  catch (e) { say(e.message, "err"); }
};

async function deployApp(a) {
  say("");
  try { await api("POST", "/api/apps/" + encodeURIComponent(a.name) + "/deploy"); say("Deploy of " + a.name + " started. The manifests apply in order.", "ok"); await loadApps(); }
  catch (e) { say(e.message, "err"); }
}

async function moveManifest(a, i, step) {
  say(""); const names = a.manifests.map((m) => m.name); [names[i], names[i + step]] = [names[i + step], names[i]];
  try { await api("POST", "/api/apps/" + encodeURIComponent(a.name) + "/order", { names }); await loadApps(); }
  catch (e) { say(e.message, "err"); }
}

async function openManifest(app, name) {
  hideForms(); const f = $("manifest-form"); f.hidden = false;
  editingManifest = { app: app.name, name };
  $("manifest-title").textContent = name ? "Manifest " + name + " of " + app.name : "New manifest of " + app.name;
  f.name.value = name || ""; f.name.disabled = !!name; f.content.value = "";
  if (name) {
    try { const { manifest } = await api("GET", "/api/apps/" + encodeURIComponent(app.name) + "/manifests/" + encodeURIComponent(name)); f.content.value = manifest.content; }
    catch (e) { say(e.message, "err"); }
  }
  f.scrollIntoView({ block: "nearest" });
}
$("manifest-cancel").onclick = () => { $("manifest-form").hidden = true; };
$("manifest-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, name = editingManifest.name || f.name.value.trim();
  try {
    await api("PUT", "/api/apps/" + encodeURIComponent(editingManifest.app) + "/manifests/" + encodeURIComponent(name), { content: f.content.value });
    f.hidden = true; say("Manifest " + name + " saved. The dry run and the apply run now.", "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); }
};

function askDelete(app, manifest) {
  hideForms(); deletingTarget = { app: app.name, manifest: manifest && manifest.name };
  $("delete-objects").checked = false; $("delete-form").hidden = false;
  $("delete-title").textContent = manifest ? "Delete manifest " + manifest.name + " of " + app.name : "Delete app " + app.name;
  $("delete-text").textContent = manifest
    ? "The manifest leaves the appliance. The objects it applied stay in the cluster unless you tick the box."
    : "The app and its manifests leave the appliance. The objects stay in the cluster unless you tick the box. With the box ticked they are deleted in reverse order of the manifests.";
  $("delete-form").scrollIntoView({ block: "nearest" });
}
$("delete-cancel").onclick = () => { $("delete-form").hidden = true; };
$("delete-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const d = deletingTarget, objects = $("delete-objects").checked, what = d.manifest ? "Manifest " + d.manifest : "App " + d.app;
  const path = "/api/apps/" + encodeURIComponent(d.app) + (d.manifest ? "/manifests/" + encodeURIComponent(d.manifest) : "");
  try {
    await api("DELETE", path + (objects ? "?objects=true" : ""));
    $("delete-form").hidden = true; say(what + (objects ? " is being deleted with its objects" : " deleted"), "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); }
};

const waiting = (n) => n.status === "pre_config" && !n.pre_config;

async function load() {
  await loadAdmins();
  await loadPools();
  await loadApps();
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
    tr.append(tdNode(pick), name, td(n.pool), td(f.ip || "", "mono"), td(hardware(f), "hw"), state, td(describePre(n.pre_config)), seen);
    const act = td("", "acts");
    act.append(btn("Pre-config", "", () => openForm(n)), btn("Reboot", "", () => doReboot(n), !n.pre_config),
               btn("Deprovision", "danger", () => deprovision(n)));
    tr.append(act); body.append(tr);
  }
  finish(body, "No worker has been discovered yet. Power on a node set to boot from the network.");
  const o = $("ops"); o.replaceChildren();
  for (const r of ops) {
    const tr = document.createElement("tr");
    tr.append(td(r.kind === "relabel_worker" ? "Relabel" : "Remove"), td(r.name), tdNode(pill(r.state, stateCls(r.state))), td(r.message || r.progress || "", "pre")); o.append(tr);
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

// A disk is named by what survives a reboot: its filesystem UUID, else its serial or WWN.
function diskId(d) { return d.uuid ? "uuid:" + d.uuid : d.serial ? "serial:" + d.serial : d.wwn ? "wwn:" + d.wwn : null; }

function diskSelect(value) {
  const s = document.createElement("select"); s.name = "disk"; s.required = true;
  const first = document.createElement("option"); first.value = ""; first.textContent = "choose a disk"; s.append(first);
  for (const d of ((editing.hw_facts || {}).disks || [])) {
    const o = document.createElement("option"), id = diskId(d);
    o.value = id || ""; o.disabled = !id;
    o.textContent = d.name + " " + (d.size_bytes ? (d.size_bytes / 2 ** 30).toFixed(0) + " GiB " : "") +
      (d.rotational === false ? "SSD " : d.rotational === true ? "HDD " : "") + (id ? id : "(no UUID, serial or WWN: cannot be named)");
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
    $("pre-os").value = r.os; fillMounts(r.mounts);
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
  if (n.pre_config) $("pre-os").value = n.pre_config.os;
  else suggest(sel.value);
  $("pre").scrollIntoView({ block: "nearest" });
}
$("pre-pool").onchange = (ev) => suggest(ev.target.value);

async function doReboot(n) {
  say("");
  try { const r = await api("POST", "/api/nodes/" + n.node_id + "/reboot"); say("Reboot sent to " + nodeName(n) + " (" + r.ip + ":" + r.port + ")", "ok"); }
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
              { os: ev.target.os.value, pool: ev.target.pool.value, hostname: ev.target.hostname.value.trim(), mounts });
    $("pre").hidden = true; say("Pre-config saved", "ok"); await load();
  } catch (e) { say(e.message, "err"); }
};
$("cancel").onclick = () => { $("pre").hidden = true; };

start(load);
