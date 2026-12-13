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

async function load() {
  await loadAdmins();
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
    tr.append(name, td(f.ip || "", "mono"), td(hardware(f), "hw"), state, td(describePre(n.pre_config)), seen);
    const act = td("", "acts");
    act.append(btn("Pre-config", "", () => openForm(n)), btn("Reboot", "", () => doReboot(n), !n.pre_config),
               btn("Deprovision", "danger", () => deprovision(n)));
    tr.append(act); body.append(tr);
  }
  finish(body, "No worker has been discovered yet. Power on a node set to boot from the network.");
  const o = $("ops"); o.replaceChildren();
  for (const r of ops) {
    const tr = document.createElement("tr");
    tr.append(td(r.name), tdNode(pill(r.state, stateCls(r.state))), td(r.message || r.progress || "", "pre")); o.append(tr);
  }
  finish(o, "None in the last 24 hours.");
}

async function deprovision(n) {
  say("");
  if (!confirm("Deprovision " + nodeName(n) + "?\nThe node is drained and powered off, and its record is deleted. " +
               "Its disks keep their data. If it boots again, it appears as a new node.")) return;
  try { await api("POST", "/api/nodes/" + n.node_id + "/deprovision"); say("Removal of " + nodeName(n) + " queued", "ok"); await load(); }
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
  editing = n; $("pre").hidden = false; $("pre-name").textContent = nodeName(n);
  $("pre-host").value = n.hostname || ""; $("pre-host").disabled = n.status !== "pre_config";
  const box = $("mounts"); box.replaceChildren();
  const mounts = (n.pre_config && n.pre_config.mounts) || [];
  mounts.forEach((m) => box.append(mountRow(m.disk, m.mountpoint, m.fstype)));
  const add = btn("Add mount", "", () => box.insertBefore(mountRow(), add));
  box.append(add);
  $("pre").scrollIntoView({ block: "nearest" });
}

async function doReboot(n) {
  say("");
  try { const r = await api("POST", "/api/nodes/" + n.node_id + "/reboot"); say("Reboot sent to " + nodeName(n) + " (" + r.ip + ":" + r.port + ")", "ok"); }
  catch (e) { say(e.message, "err"); }
}

$("pre").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const mounts = [...$("mounts").querySelectorAll("div.mount")].map((r) => ({
    disk: r.querySelector("[name=disk]").value.trim(),
    mountpoint: r.querySelector("[name=mountpoint]").value.trim(),
    fstype: r.querySelector("[name=fstype]").value }));
  try {
    await api("PUT", "/api/nodes/" + editing.node_id + "/pre-config", { os: ev.target.os.value, hostname: ev.target.hostname.value.trim(), mounts });
    $("pre").hidden = true; say("Pre-config saved", "ok"); await load();
  } catch (e) { say(e.message, "err"); }
};
$("cancel").onclick = () => { $("pre").hidden = true; };

start(load);
