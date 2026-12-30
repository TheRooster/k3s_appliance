"use strict";
// Operations on nodes. A card shows what an operation needs and its result. The state of the cluster is on the dashboard.
let poolList = [], timer = null;

// Cards that did not change stay in place, so a refresh takes no focus away.
function put(box, nodes) {
  const next = el("div", "", ...nodes);
  if (box.innerHTML !== next.innerHTML) box.replaceChildren(...next.childNodes);
}

const OPS = { remove_worker: "Deprovision", relabel_worker: "Relabel", reboot_worker: "Reboot", remove_admin: "Removal", cleanup_join: "Cleanup" };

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
  act.append(...workerButtons(n, op, editNode, load));
  // The pool has another version since this node booted (worker images plan, step 8).
  const stale = n.needs_reboot ? [el("p", "note", "Runs an older image of pool " + n.pool + ". Reboot to update.")] : [];
  card.append(...sshLine(n), ...stale, ...opLine(op), act);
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

// The common node card, with the removal state and the buttons, as nodeCard does for a worker.
function adminNodeCard(n, ops, last, status) {
  const op = ops.find((o) => o.node_id === n.node_id), card = adminCard(n, status);
  card.append(...opLine(op, "remove_admin"), el("div", "actions", ...adminButtons(n, op, last, load)));
  return card;
}

const JOIN_NOTE = { issued: "Run the join command on the new node.", requested: "Compare the fingerprint, then confirm.", confirmed: "Starts in a moment." };
function joinCard(r, ops) {
  const op = ops.find((o) => o.node_id.startsWith("join " + r.join_id + " ")), act = el("div", "actions");
  if (r.state === "requested") act.append(btn("Confirm", "primary need-AdminNode-write", () => confirmJoin(r)));
  if (r.state === "failed" && r.hostname) act.append(btn("Clean up", "need-AdminNode-write", () => cleanupJoin(r, false), isOpen(op)), btn("Clean up (node is gone)", "danger need-AdminNode-write", () => cleanupJoin(r, true), isOpen(op)));
  const text = r.message || r.progress || JOIN_NOTE[r.state] || "";
  return el("article", "admin join", el("div", "top", el("h3", "", r.hostname || "New admin node"), pill("join " + r.state, stateCls(r.state))),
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
  const [admins, workers, pools, status] = await Promise.all([readOr("AdminNode", "/api/admin-nodes", { nodes: [], joins: [], ops: [] }),
    readOr("Node", "/api/nodes", { nodes: [], ops: [], discovery: {} }), readOr("Pool", "/api/pools", { pools: [] }), readOr("Status", "/api/status", EMPTY_STATUS)]);
  poolList = pools.pools; workerOps = workers.ops;
  const fresh = workers.nodes.filter(waiting);
  for (const id of [...selected]) if (!fresh.some((n) => n.node_id === id)) selected.delete(id);
  $("waiting-count").textContent = fresh.length || ""; waitingCount = fresh.length; drawTabs(); $("bulk").hidden = !fresh.length;
  put($("waiting"), fresh.length ? fresh.map((n) => nodeCard(n, workerOps)) : [el("p", "note", "No node waits for setup. A node set to boot from the network appears here.")]);
  const bulk = $("bulk-pool"), keep = bulk.value;
  bulk.replaceChildren(...["", ...poolList.map((p) => p.name)].map((name) => { const o = el("option", "", name || "choose a pool"); o.value = name; return o; }));
  bulk.value = keep; picked();
  showTabs(workers.nodes.filter((n) => !waiting(n)).sort(byState), poolList.map((p) => p.name));

  const joins = admins.joins.filter((r) => joinIsOpen(r, admins.ops));
  put($("admins"), [...admins.nodes.map((n) => adminNodeCard(n, admins.ops, admins.nodes.length < 2, status)), ...joins.map((r) => joinCard(r, admins.ops))]);
  // Operations run in the join service, and a new admin node sends its request by itself. Look again until all is done.
  clearTimeout(timer);
  if ([...workers.ops, ...admins.ops].some(isOpen) || joins.some((r) => r.state !== "failed")) timer = setTimeout(() => { if (!$("main").hidden) load().catch(() => {}); }, 4000);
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

// The form opens under the cards that the node is in.
function editNode(n) { $(waiting(n) ? "waiting" : "workers").after($("pre")); openForm(n); }

// 3 tabs: waiting nodes, workers and admin nodes. The URL fragment keeps the tab across a reload.
const TABS = [["waiting", "Waiting"], ["workers", "Worker nodes"], ["admins", "Admin nodes"]];
const tabOfHash = () => (TABS.some(([k]) => "#" + k === location.hash) ? location.hash.slice(1) : "waiting");
let tab = tabOfHash(), waitingCount = 0;
window.onhashchange = () => { tab = tabOfHash(); drawTabs(); };
function drawTabs() {
  const bar = $("node-tabs"), focused = bar.contains(document.activeElement);
  bar.replaceChildren(...TABS.map(([key, name]) => {
    const t = el("button", "", name, ...(key === "waiting" && waitingCount ? [el("span", "count", String(waitingCount))] : []));
    t.type = "button"; t.setAttribute("role", "tab"); t.setAttribute("aria-selected", String(key === tab));
    t.setAttribute("aria-controls", "tab-" + key); t.tabIndex = key === tab ? 0 : -1;
    t.onclick = () => chooseTab(key); return t;
  }));
  for (const [key] of TABS) $("tab-" + key).hidden = key !== tab;
  if (focused) bar.querySelector("[aria-selected=true]").focus();
}
function chooseTab(key) { tab = key; history.replaceState(null, "", "#" + key); drawTabs(); $("node-tabs").querySelector("[aria-selected=true]").focus(); }
$("node-tabs").onkeydown = (ev) => {
  const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key], keys = TABS.map(([k]) => k);
  if (!step) return;
  ev.preventDefault(); chooseTab(keys[(keys.indexOf(tab) + step + keys.length) % keys.length]);
};
drawTabs();

start(load);
