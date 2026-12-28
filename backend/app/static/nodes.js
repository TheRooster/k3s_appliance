"use strict";
// Operations on nodes. A card shows what an operation needs and its result. The state of the cluster is on the dashboard.
let editing = null, poolList = [], timer = null;

// Cards that did not change stay in place, so a refresh takes no focus away.
function put(box, nodes) {
  const next = el("div", "", ...nodes);
  if (box.innerHTML !== next.innerHTML) box.replaceChildren(...next.childNodes);
}

const OPS = { remove_worker: "Deprovision", relabel_worker: "Relabel", reboot_worker: "Reboot", remove_admin: "Removal", cleanup_join: "Cleanup" };
const isOpen = (op) => !!op && ["requested", "running"].includes(op.state);

// The last operation of a node, while it is open or when it failed.
function opLine(op, kind) {
  if (!op || op.state === "done") return [];
  const text = op.state === "requested" ? "queued" : op.state === "running" ? op.progress || "running" : "failed: " + (op.message || "no reason given");
  return [el("p", "op" + (op.state === "failed" ? " err" : ""), OPS[kind || op.kind] + " " + text)];
}

// What an operator needs to log in to a worker before it boots with its pre-config: the command, and the host key to
// compare. The key is new on every boot, so the fingerprint comes from the worker's own report.
function sshLine(n) {
  const s = (n.hw_facts || {}).ssh;
  if (n.status !== "pre_config" || !s) return [];
  if (s.state !== "ready") return [el("p", "ssh", "SSH: " + (s.state === "no-keys" ? "no key stored" : "installing" + (s.tools ? "" : " tools")))];
  return [el("p", "ssh mono", "ssh root@" + n.hw_facts.ip, el("small", "", s.host_key || "host key unknown"))];
}

const selected = new Set();
function nodeCard(n, ops) {
  const card = workerCard(n), op = ops.find((o) => o.node_id === n.node_id), act = el("div", "actions");
  if (waiting(n)) {
    const pick = el("input", "pick"); pick.type = "checkbox"; pick.value = n.node_id;
    pick.setAttribute("aria-label", "select " + nodeName(n));
    pick.onchange = () => { if (pick.checked) selected.add(n.node_id); else selected.delete(n.node_id); picked(); };
    card.querySelector(".top").prepend(pick);
  }
  // A configured node in discovery reboots through its listener. A joined node is drained, rebooted by a job and
  // uncordoned (generic worker ops plan, R5).
  if (n.status === "pre_config" && n.pre_config) act.append(btn("Reboot", "primary", () => doReboot(n)));
  if (n.status === "active") act.append(btn("Reboot", "", () => doReboot(n), isOpen(op)));
  act.append(btn(waiting(n) ? "Set up" : "Edit", waiting(n) ? "primary" : "", () => openForm(n)), btn("Deprovision", "danger", () => deprovision(n), isOpen(op)));
  card.append(...sshLine(n), ...opLine(op), act);
  return card;
}

function picked() {
  const all = [...document.querySelectorAll("input.pick")];
  for (const c of all) c.checked = selected.has(c.value);
  const n = selected.size;
  $("pick-all").checked = n > 0 && n === all.length; $("pick-all").indeterminate = n > 0 && n < all.length;
  $("bulk-assign").disabled = !n || !$("bulk-pool").value;
  $("bulk-assign").textContent = n ? "Assign pool to " + n : "Assign pool";
}
$("pick-all").onchange = (ev) => { for (const c of document.querySelectorAll("input.pick")) { if (ev.target.checked) selected.add(c.value); else selected.delete(c.value); } picked(); };
$("bulk-pool").onchange = picked;

function factList(facts) {
  const list = el("dl");
  for (const [k, v, cls] of facts) list.append(el("dt", "", k), el("dd", cls || "", v == null || v === "" ? "\u2013" : String(v)));
  return list;
}

function adminCard(n, ops, last) {
  const op = ops.find((o) => o.node_id === n.node_id), stop = last || isOpen(op);
  return el("article", "admin", el("div", "top", el("h3", "", n.hostname), el("span", "mono", n.internal_ip)),
    factList([["Joined", when(n.joined_at).textContent], ["VRRP priority", n.vrrp_priority], ["SSH host key", n.fingerprint, "mono"]]), ...opLine(op, "remove_admin"),
    el("div", "actions", btn("Remove", "", () => removeAdmin(n), stop), btn("Remove dead node", "danger", () => forceRemoveAdmin(n), stop)));
}

const JOIN_NOTE = { issued: "Run the join command on the new node.", requested: "Compare the fingerprint, then confirm.", confirmed: "Starts in a moment." };
function joinCard(r, ops) {
  const op = ops.find((o) => o.node_id.startsWith("join " + r.join_id + " ")), act = el("div", "actions");
  if (r.state === "requested") act.append(btn("Confirm", "primary", () => confirmJoin(r)));
  if (r.state === "failed" && r.hostname) act.append(btn("Clean up", "", () => cleanupJoin(r, false), isOpen(op)), btn("Clean up (node is gone)", "danger", () => cleanupJoin(r, true), isOpen(op)));
  const text = r.message || r.progress || JOIN_NOTE[r.state] || "";
  return el("article", "admin", el("div", "top", el("h3", "", r.hostname || "New admin node"), pill("join " + r.state, stateCls(r.state))),
    factList([["Address", r.address, "mono"], ["SSH host key", r.fingerprint, "mono"]]), el("p", "op" + (r.state === "failed" ? " err" : ""), text), ...opLine(op, "cleanup_join"), act);
}

// A join is shown while the operator can act on it or it runs. A failed one goes away when its cleanup is done.
function joinIsOpen(r, ops) {
  if (r.state === "done" || (r.expired && ["issued", "requested"].includes(r.state))) return false;
  const op = ops.find((o) => o.node_id.startsWith("join " + r.join_id + " "));
  return !(r.state === "failed" && op && op.state === "done");
}

let workerOps = [];
const showTabs = poolTabs($("pool-tabs"), (list, pool) => put($("workers"), list.length ? list.map((n) => nodeCard(n, workerOps)) :
  [el("p", "note", pool ? "Pool " + pool + " has no worker." : "No worker yet. Set up a waiting node first.")]));

async function load() {
  const [admins, workers, pools] = await Promise.all([api("GET", "/api/admin-nodes"), api("GET", "/api/nodes"), api("GET", "/api/pools"), loadKeys()]);
  poolList = pools.pools; workerOps = workers.ops;
  const fresh = workers.nodes.filter(waiting);
  for (const id of [...selected]) if (!fresh.some((n) => n.node_id === id)) selected.delete(id);
  $("waiting-count").textContent = fresh.length || ""; $("bulk").hidden = !fresh.length;
  put($("waiting"), fresh.length ? fresh.map((n) => nodeCard(n, workerOps)) : [el("p", "note", "No node waits for setup. A node set to boot from the network appears here.")]);
  const bulk = $("bulk-pool"), keep = bulk.value;
  bulk.replaceChildren(...["", ...poolList.map((p) => p.name)].map((name) => { const o = el("option", "", name || "choose a pool"); o.value = name; return o; }));
  bulk.value = keep; picked();
  showTabs(workers.nodes.filter((n) => !waiting(n)).sort(byState), poolList.map((p) => p.name));

  const joins = admins.joins.filter((r) => joinIsOpen(r, admins.ops));
  put($("admins"), [...admins.nodes.map((n) => adminCard(n, admins.ops, admins.nodes.length < 2)), ...joins.map((r) => joinCard(r, admins.ops))]);
  // Operations run in the join service, and a new admin node sends its request by itself. Look again until all is done.
  clearTimeout(timer);
  if ([...workers.ops, ...admins.ops].some(isOpen) || joins.some((r) => r.state !== "failed")) timer = setTimeout(() => { if (!$("main").hidden) load().catch(() => {}); }, 4000);
}

async function removeAdmin(n) {
  say("");
  if (!confirm("Remove admin node " + n.hostname + " (" + n.internal_ip + ")?\nThe VIPs and the database leader move away, " +
               "the node leaves etcd, Patroni and k3s, and its services, secrets and cluster data are deleted. " +
               "It can join again later with a new join command.")) return;
  try { await api("POST", "/api/admin-nodes/" + encodeURIComponent(n.node_id) + "/remove", { force: false }); say("Removal of " + n.hostname + " queued", "ok"); await load(); }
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
  try { await api("POST", "/api/admin-nodes/join/" + r.join_id + "/cleanup", body); say("Cleanup of " + r.hostname + " queued", "ok"); await load(); }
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
  try { await api("POST", "/api/admin-nodes/" + encodeURIComponent(n.node_id) + "/remove", { force: true, confirm: typed }); say("Forced removal of " + n.hostname + " queued", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

async function confirmJoin(r) {
  say("");
  if (!confirm("Join " + r.hostname + " at " + r.address + "?\nCompare this fingerprint with the one the new node printed:\n" + r.fingerprint)) return;
  try { await api("POST", "/api/admin-nodes/join/" + r.join_id + "/confirm"); say("Join of " + r.hostname + " confirmed", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

$("add-admin").onclick = async () => {
  say("");
  try {
    const r = await api("POST", "/api/admin-nodes/join");
    $("join-text").textContent = r.command;
    const d = new Date(r.expires_at); $("join-exp").textContent = isNaN(d) ? r.expires_at : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    $("join-cmd").hidden = false;
    await load();
  } catch (e) { say(e.message, "err"); }
};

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

$("bulk-assign").onclick = async () => {
  say("");
  const ids = [...selected], pool = $("bulk-pool").value;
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
  // The form opens under the cards that the node is in.
  $(waiting(n) ? "waiting" : "workers").after($("pre"));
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
