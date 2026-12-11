"use strict";
{
const $ = (id) => document.getElementById(id);
let editing = null;

function say(text, cls) { const m = $("msg"); m.textContent = text || ""; m.className = cls || ""; }

async function api(method, path, body) {
  const opts = { method, headers: {}, credentials: "same-origin" };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(path, opts);
  let data = {};
  try { data = await r.json(); } catch (e) { /* empty body */ }
  if (r.status === 401 && path !== "/api/login") { show(false); throw new Error("sign in again"); }
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

function show(signedIn, user) {
  $("login").hidden = signedIn; $("main").hidden = !signedIn; $("bar").hidden = !signedIn;
  if (signedIn) $("who").textContent = user || "";
}

function td(text, cls) { const c = document.createElement("td"); c.textContent = text == null ? "" : text; if (cls) c.className = cls; return c; }
function tdNode(node, cls) { const c = document.createElement("td"); c.append(node); if (cls) c.className = cls; return c; }
function pill(text, cls) { const s = document.createElement("span"); s.className = "pill " + cls; s.textContent = text; return s; }
function btn(text, cls, fn, disabled) {
  const b = document.createElement("button"); b.type = "button"; b.textContent = text; if (cls) b.className = cls;
  b.disabled = !!disabled; b.onclick = fn; return b;
}
function lamp(name, note, colour) {
  const d = document.createElement("div"); d.className = "lamp"; d.style.setProperty("--c", "var(--" + colour + ")");
  const i = document.createElement("i"), s = document.createElement("small");
  s.textContent = note; d.append(i, name, s); return d;
}
// Local time, with the full stamp on hover.
function when(iso) {
  const c = td("", "when"); if (!iso) return c;
  const d = new Date(iso);
  c.textContent = isNaN(d) ? iso : d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  c.title = iso; return c;
}
// Copy each column head onto its cells, for the stacked phone layout. An empty body gets one row.
function finish(tbody, empty) {
  const heads = [...tbody.closest("table").querySelectorAll("th")].map((h) => h.textContent);
  if (!tbody.children.length) {
    const tr = document.createElement("tr"), c = td(empty, "none"); c.colSpan = heads.length; tr.append(c); tbody.append(tr); return;
  }
  for (const tr of tbody.children) [...tr.children].forEach((c, i) => { c.dataset.l = heads[i] || ""; });
}
function stateCls(s) { return { done: "g", failed: "r", running: "b", queued: "a", requested: "a", issued: "m" }[s] || "m"; }

function hardware(f) {
  const parts = [];
  if (f.cpu_cores) parts.push(f.cpu_cores + " cores" + (f.cpu_mhz ? " " + (f.cpu_mhz / 1000).toFixed(1) + " GHz" : ""));
  if (f.memory_bytes) parts.push((f.memory_bytes / 2 ** 30).toFixed(1) + " GiB");
  if (f.arch) parts.push(f.arch);
  (f.disks || []).forEach((d) => parts.push("disk " + d.name + (d.size_bytes ? " " + (d.size_bytes / 2 ** 30).toFixed(0) + " GiB" : "")));
  if ((f.other_macs || []).length) parts.push("other MACs: " + f.other_macs.join(", "));
  return parts.join(", ");
}

function clusterState(n) {
  if (n.k8s_ready === true) return ["Ready", "g"];
  if (n.k8s_ready === false) return ["NotReady", "a"];
  return ["Not joined", "m"];
}

function nodeStatus(n) {
  if (n.status === "active") return ["Active", "g"];
  if (n.status === "lost") return ["Lost", "r"];
  if (n.status === "pre_config") return n.pre_config ? ["Pre-config set", "b"] : ["Waiting for pre-config", "a"];
  return [n.status || "unknown", "m"];
}

// Lamp colour for the map: lost and not ready first, then joined, then waiting.
function lampColour(n) {
  if (n.status === "lost") return "red";
  if (n.k8s_ready === false) return "amber";
  if (n.k8s_ready === true) return "green";
  return n.pre_config ? "blue" : "amber";
}

function describePre(p) {
  if (!p) return "not set";
  return p.os + (p.mounts && p.mounts.length ? ": " + p.mounts.map((m) => m.disk + " on " + m.mountpoint).join(", ") : "");
}

async function loadAdmins() {
  const { nodes, joins, ops } = await api("GET", "/api/admin-nodes");
  $("admin-count").textContent = nodes.length;
  $("admin-lamps").replaceChildren(...nodes.map((n) => lamp(n.hostname, n.internal_ip, "green")));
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

async function load() {
  await loadAdmins();
  const { nodes, ops, discovery: d } = await api("GET", "/api/nodes");
  const full = d.pending >= d.max_pending;
  $("disc-count").textContent = d.pending + " / " + d.max_pending;
  $("meter-fill").style.width = Math.min(100, 100 * d.pending / d.max_pending) + "%";
  $("meter").className = "meter" + (full ? " full" : "");
  $("discovery").textContent = "Nodes waiting for pre-config. " + d.new_last_hour + " new in the last hour." +
    (full ? " Discovery is full: new nodes are refused until rows are deprovisioned." : "") +
    " A node with no pre-config, unseen for 24 hours and with no DHCP lease, is deleted.";
  $("discovery").className = full ? "err" : "";
  const ready = nodes.filter((n) => n.k8s_ready === true).length;
  $("worker-count").textContent = nodes.length ? ready + " of " + nodes.length + " Ready" : "0";
  $("worker-lamps").replaceChildren(...nodes.map((n) => lamp(n.label || n.current_mac, nodeStatus(n)[0], lampColour(n))));
  const body = $("nodes"); body.replaceChildren();
  for (const n of nodes) {
    const f = n.hw_facts || {}, tr = document.createElement("tr");
    const [st, sc] = nodeStatus(n), [cl, cc] = clusterState(n);
    const mac = td(n.current_mac, "mono"), vend = document.createElement("small"); vend.textContent = n.vendor || ""; mac.append(vend);
    const state = tdNode(pill(st, sc)); state.append(pill(cl, cc));
    const seen = when(n.last_seen_at), first = document.createElement("small");
    first.textContent = "found " + when(n.created_at).textContent; seen.append(first);
    tr.append(mac, td(f.ip || "", "mono"), td(hardware(f), "hw"), state, td(describePre(n.pre_config)), seen);
    const act = td("", "acts");
    act.append(btn("Pre-config", "", () => openForm(n)), btn("Reboot", "", () => doReboot(n), !n.pre_config),
               btn("Deprovision", "danger", () => deprovision(n)));
    tr.append(act); body.append(tr);
  }
  finish(body, "No worker has been discovered yet. Power on a node set to boot from the network.");
  const o = $("ops"); o.replaceChildren();
  for (const r of ops) {
    const tr = document.createElement("tr");
    tr.append(td(r.node_id, "mono"), tdNode(pill(r.state, stateCls(r.state))), td(r.message || r.progress || "", "pre")); o.append(tr);
  }
  finish(o, "None in the last 24 hours.");
}

async function deprovision(n) {
  say("");
  if (!confirm("Deprovision " + n.current_mac + "?\nThe node is drained and powered off, and its record is deleted. " +
               "Its disks keep their data. If it boots again, it appears as a new node.")) return;
  try { await api("POST", "/api/nodes/" + n.node_id + "/deprovision"); say("Removal of " + n.current_mac + " queued", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

function mountRow(disk, point, fs) {
  const row = document.createElement("div"); row.className = "mount";
  const d = document.createElement("input"); d.name = "disk"; d.value = disk || ""; d.placeholder = "disk, e.g. vda"; d.required = true;
  const p = document.createElement("input"); p.name = "mountpoint"; p.value = point || ""; p.placeholder = "/var/lib/data"; p.required = true;
  const s = document.createElement("select"); s.name = "fstype";
  for (const f of ["ext4", "xfs"]) { const o = document.createElement("option"); o.value = o.textContent = f; s.append(o); }
  s.value = fs || "ext4";
  row.append(d, p, s, btn("Remove", "", () => row.remove()));
  return row;
}

function openForm(n) {
  editing = n; $("pre").hidden = false; $("pre-mac").textContent = n.current_mac;
  const box = $("mounts"); box.replaceChildren();
  const mounts = (n.pre_config && n.pre_config.mounts) || [];
  mounts.forEach((m) => box.append(mountRow(m.disk, m.mountpoint, m.fstype)));
  const add = btn("Add mount", "", () => box.insertBefore(mountRow(), add));
  box.append(add);
  $("pre").scrollIntoView({ block: "nearest" });
}

async function doReboot(n) {
  say("");
  try { const r = await api("POST", "/api/nodes/" + n.node_id + "/reboot"); say("Reboot sent to " + r.ip + ":" + r.port, "ok"); }
  catch (e) { say(e.message, "err"); }
}

$("pre").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const mounts = [...$("mounts").querySelectorAll("div.mount")].map((r) => ({
    disk: r.querySelector("[name=disk]").value.trim(),
    mountpoint: r.querySelector("[name=mountpoint]").value.trim(),
    fstype: r.querySelector("[name=fstype]").value }));
  try {
    await api("PUT", "/api/nodes/" + editing.node_id + "/pre-config", { os: ev.target.os.value, mounts });
    $("pre").hidden = true; say("Pre-config saved", "ok"); await load();
  } catch (e) { say(e.message, "err"); }
};
$("cancel").onclick = () => { $("pre").hidden = true; };

$("login").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target;
  try {
    const r = await api("POST", "/api/login", { username: f.username.value, password: f.password.value });
    f.password.value = ""; show(true, r.user); await load();
  } catch (e) { say(e.message, "err"); }
};
$("logout").onclick = async () => { await api("POST", "/api/logout"); show(false); };

(async () => {
  try { const me = await api("GET", "/api/me"); show(true, me.user); await load(); }
  catch (e) { show(false); }
})();
}
