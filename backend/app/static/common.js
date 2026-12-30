"use strict";
const $ = (id) => document.getElementById(id);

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

// The header and the sign-in form are the same on every page. Signed out, the header has Dashboard and Login only.
const PAGES = [["/ui/", "Dashboard"], ["/ui/apps/", "Apps"], ["/ui/pools/", "Pools"], ["/ui/nodes/", "Nodes"], ["/ui/images/", "Images"], ["/ui/admin/", "Admin"]];
// The objects whose read permission shows each page in the menu. One of them is enough.
const PAGE_READS = { "/ui/": ["Status"], "/ui/apps/": ["App", "Namespace"], "/ui/pools/": ["Pool"], "/ui/nodes/": ["Node", "AdminNode"],
  "/ui/images/": ["Image"], "/ui/admin/": ["Certificate", "SSHKey", "User", "Role", "Audit"] };
const LOGO = '<svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true"><g fill="none" stroke="#fff" stroke-width="1.5"><rect x="1" y="2" width="20" height="5" rx="1.5"/><rect x="1" y="9" width="20" height="5" rx="1.5"/><rect x="1" y="16" width="20" height="5" rx="1.5"/></g><circle cx="17" cy="4.5" r="1.3" fill="#3fbf6f"/><circle cx="17" cy="11.5" r="1.3" fill="#3fbf6f"/><circle cx="17" cy="18.5" r="1.3" fill="#e6a23c"/></svg>';
$("top").innerHTML = '<div class="wrap"><h1>' + LOGO + 'K8S Appliance</h1><nav>' + PAGES.map(([url, name], i) =>
  '<a href="' + url + '"' + (i ? ' class="auth" hidden' : "") + (url === location.pathname ? ' aria-current="page"' : "") + ">" + name + "</a>").join("") +
  '</nav><div class="who"><a href="#login" id="login-link" hidden>Login</a><span id="who" class="auth" hidden></span><button id="logout" class="auth" hidden>Sign out</button></div></div>';
$("login").innerHTML = '<h2>Sign in</h2><label>User <input id="login-user" name="username" autocomplete="username" required></label>' +
  '<label>Password <input id="login-pass" name="password" type="password" autocomplete="current-password" required></label><button class="primary">Sign in</button>';
$("login-link").onclick = (ev) => { ev.preventDefault(); $("login-user").focus(); };

// The grants of the signed-in user (permissions.py). can() answers as the backend does: a grant covers an object, an
// action and a scope, or * for each. Without a scope it asks for any scope. The backend refuses anyway.
let GRANTS = [];
function can(object, action, scope) {
  return GRANTS.some((g) => (g.object === object || g.object === "*") && (g.action === action || g.action === "*")
    && (scope === undefined || g.scope === "*" || g.scope === scope));
}
// Controls marked need-<Object>-<action> hide when no grant gives that permission for any scope.
const NEEDS = ["Node", "AdminNode", "Pool", "Image", "Namespace", "App", "SSHKey", "User", "Role", "Audit", "Certificate"].flatMap((o) =>
  ["read", "write", "delete"].map((a) => [o, a]));
// A GET of a list the user may not read gives empty, so a page shows what it can.
const EMPTY_STATUS = { pools: [], cluster_apps: [], reconcilers: [], services: [], database: [], vips: {} };
function readOr(object, path, empty) { return can(object, "read") ? api("GET", path) : Promise.resolve(empty); }
function show(signedIn, me) {
  $("login").hidden = signedIn; $("main").hidden = !signedIn; $("login-link").hidden = signedIn;
  for (const e of document.querySelectorAll("header .auth")) e.hidden = !signedIn;
  GRANTS = (signedIn && me && me.grants) || [];
  if (signedIn) $("who").textContent = me ? me.user + (me.roles.length ? " (" + me.roles.join(", ") + ")" : "") : "";
  if (!signedIn) return;
  for (const a of document.querySelectorAll("header nav a.auth")) {
    a.hidden = !(PAGE_READS[a.getAttribute("href")] || []).some((o) => can(o, "read"));
  }
  let style = $("need-style");
  if (!style) { style = document.createElement("style"); style.id = "need-style"; document.head.append(style); }
  style.textContent = NEEDS.filter(([o, a]) => !can(o, a)).map(([o, a]) => ".need-" + o + "-" + a).join(",") + "{display:none!important}";
}

function td(text, cls) { const c = document.createElement("td"); c.textContent = text == null ? "" : text; if (cls) c.className = cls; return c; }
function tdNode(node, cls) { const c = document.createElement("td"); c.append(node); if (cls) c.className = cls; return c; }
function pill(text, cls) { const s = document.createElement("span"); s.className = "pill " + cls; s.textContent = text; return s; }
function btn(text, cls, fn, disabled) {
  const b = document.createElement("button"); b.type = "button"; b.textContent = text; if (cls) b.className = cls;
  b.disabled = !!disabled; b.onclick = fn; return b;
}
function el(tag, cls, ...children) { const e = document.createElement(tag); if (cls) e.className = cls; e.append(...children); return e; }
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

function ago(iso) {
  const s = Math.max(0, (Date.now() - new Date(iso)) / 1000);
  if (!iso || isNaN(s)) return "never";
  if (s < 90) return "just now";
  const [n, unit] = s < 5400 ? [s / 60, "min"] : s < 129600 ? [s / 3600, "h"] : [s / 86400, "days"];
  return Math.round(n) + " " + unit + " ago";
}

const size = (bytes) => { const g = bytes / 2 ** 30; return g >= 1000 ? (g / 1024).toFixed(1) + " TiB" : Math.round(g) + " GiB"; };

// Whole disks only, equal ones counted together. Partitions and volumes are in the pre-config form.
function storage(disks) {
  const groups = new Map();
  for (const d of (disks || []).filter((x) => (x.kind || "disk") === "disk")) {
    const key = (d.size_bytes ? size(d.size_bytes) : d.name) + (d.rotational === false ? " SSD" : d.rotational === true ? " HDD" : "");
    groups.set(key, (groups.get(key) || 0) + 1);
  }
  return [...groups].map(([key, n]) => (n > 1 ? n + " \u00d7 " : "") + key).join(", ");
}

function gpus(f) { return (f.gpus || []).filter((g) => g.discrete).map((g) => ((g.model || "").match(/\[(.+)\]/) || [])[1] || g.model || g.make || "unnamed").join(", "); }

// [text, colour, rank] of a worker. A low rank is a problem.
function workerState(n) {
  if (waiting(n)) return ["Waiting", "a", 5];
  if (n.status === "lost") return ["Lost", "r", 0];
  if (n.k8s_ready === false) return ["Not ready", "a", 1];
  if (n.k8s_ready === true) return ["Ready", "g", 4];
  return n.status === "pre_config" ? ["Pre-config set", "b", 3] : ["Not joined", "a", 2];
}

// A node that was discovered and has no pre-config yet.
const waiting = (n) => n.status === "pre_config" && !n.pre_config;

// Problems first, then by name.
function byState(a, b) { return workerState(a)[2] - workerState(b)[2] || nodeName(a).localeCompare(nodeName(b), undefined, { numeric: true }); }

// The name an operator knows a worker by. A node that is not configured yet has no hostname, only a MAC.
function nodeName(n) { return n.hostname || n.current_mac; }

const isOpen = (op) => !!op && ["requested", "running"].includes(op.state);

// The nodes page and the node page. reload reads the page data again once the removal is queued.
async function deprovision(n, reload) {
  say("");
  if (!confirm("Deprovision " + nodeName(n) + "?\nThe node is drained and powered off, and its record is deleted. " +
               "Its disks keep their data. If it boots again, it appears as a new node.")) return;
  try { await api("POST", "/api/nodes/" + n.node_id + "/deprovision"); say("Removal of " + nodeName(n) + " queued", "ok"); await reload(); }
  catch (e) { say(e.message, "err"); }
}

// The image a worker runs: the version it booted, else the pool's version it boots next. Discovery runs built-in Alpine.
function imageOf(n) { return waiting(n) ? "built-in Alpine (discovery)" : n.boot_image || n.pool_image; }

// The node page shows a worker by its node_id and an admin node by its name.
const nodeUrl = (n) => "/ui/node/?id=" + encodeURIComponent(n.node_id);
const adminUrl = (n) => "/ui/node/?admin=" + encodeURIComponent(n.node_id);

// A card's name links to the node page. The link covers the whole card, and buttons and inputs sit above it.
function cardTitle(text, url) {
  const link = el("a", "card-link", text); link.href = url;
  const h = el("h3", "", link); h.title = text; return h;
}

// The buttons of a worker, on its card and on the node page. op is the node's open operation, if any.
// A configured node in discovery reboots through its listener. A joined node is drained, rebooted by a job and
// uncordoned (generic worker ops plan, R5).
function workerButtons(n, op, edit, reload) {
  const out = [];
  // A node without a pool takes any Node write. One with a pool needs it in that pool.
  const scope = n.pool || undefined;
  if (can("Node", "write", scope)) {
    if (n.status === "pre_config" && n.pre_config) out.push(btn("Reboot", "primary", () => reboot(n, reload)));
    if (n.status === "active") out.push(btn("Reboot", "", () => reboot(n, reload), isOpen(op)));
    out.push(btn(waiting(n) ? "Set up" : "Edit", waiting(n) ? "primary" : "", () => edit(n)));
  }
  if (can("Node", "delete", scope)) out.push(btn("Deprovision", "danger", () => deprovision(n, reload), isOpen(op)));
  return out;
}

// The buttons of an admin node. The last admin node cannot be removed.
function adminButtons(n, op, last, reload) {
  const stop = last || isOpen(op);
  return [btn("Remove", "need-AdminNode-delete", () => removeAdmin(n, reload), stop), btn("Remove dead node", "danger need-AdminNode-delete", () => forceRemoveAdmin(n, reload), stop)];
}

async function reboot(n, reload) {
  say("");
  try {
    const r = await api("POST", "/api/nodes/" + n.node_id + "/reboot");
    say(r.op_id ? "Reboot of " + nodeName(n) + " queued: drain, reboot, uncordon" : "Reboot sent to " + nodeName(n) + " (" + r.ip + ":" + r.port + ")", "ok");
    if (r.op_id) await reload();
  }
  catch (e) { say(e.message, "err"); }
}

async function removeAdmin(n, reload) {
  say("");
  if (!confirm("Remove admin node " + n.hostname + " (" + n.internal_ip + ")?\nThe VIPs and the database leader move away, " +
               "the node leaves etcd, Patroni and k3s, and its services, secrets and cluster data are deleted. " +
               "It can join again later with a new join command.")) return;
  try { await api("POST", "/api/admin-nodes/" + encodeURIComponent(n.node_id) + "/remove", { force: false }); say("Removal of " + n.hostname + " queued", "ok"); await reload(); }
  catch (e) { say(e.message, "err"); }
}

async function forceRemoveAdmin(n, reload) {
  say("");
  const want = n.hostname + " is powered off";
  const typed = prompt("Forced removal of " + n.hostname + ". Nothing runs on the node itself: it leaves etcd and k3s, " +
                       "and its records are deleted. A node that is still running could keep a VIP.\n" +
                       "Power it off first, then type: " + want);
  if (typed === null) return;
  if (typed !== want) { say("Not removed: the text must be exactly \"" + want + "\"", "err"); return; }
  try { await api("POST", "/api/admin-nodes/" + encodeURIComponent(n.node_id) + "/remove", { force: true, confirm: typed }); say("Forced removal of " + n.hostname + " queued", "ok"); await reload(); }
  catch (e) { say(e.message, "err"); }
}

const CONFIG_APPS = [["haproxy", "haproxy"], ["keepalived", "keepalived"], ["nginx", "nginx"], ["iptables", "Firewall"]];

// One component of an admin node: name, a light and a word that says the same as its colour.
function light(name, cls, text, title) {
  const d = el("div", "light " + cls, el("i"), el("span", "", name), el("b", "", text));
  if (title) d.title = title;
  return d;
}

const STOPPED = { failed: ["r", "failed"], inactive: ["r", "stopped"], activating: ["a", "starting"], reloading: ["g", "running"], deactivating: ["a", "stopping"] };

// k8s-node-sync of each admin node reports every 30 seconds whether its services run. A report that is too old counts
// as none. A service that runs with a config that failed is amber: it still uses the config before. The firewall has no
// process: its reconciler compares the live rules, so the light needs that reconciler and its last result. Postgres is
// the live answer of Patroni. Grey means no data, or a standby.
function components(n, status) {
  const all = status.services[n.node_id] || {}, out = [], errors = [];
  const any = Object.values(all), fresh = any.filter((s) => s.fresh);
  if (!any.length) errors.push("No service report from this node yet");
  else if (!fresh.length) errors.push("No service report since " + ago(any[0].checked_at) + ". The node or its k8s-node-sync is down");
  const state = (key) => (all[key] && all[key].fresh ? all[key].state : null);
  const running = (label, key, app) => {
    const s = state(key), r = app && status.reconcilers.find((x) => x.node === n.node_id && x.app === app);
    const bad = r && r.status !== "ok";
    if (bad) errors.push(label + " config: " + (r.error || r.status));
    if (!s) return light(label, "m", "no report");
    if (s !== "active") { const [cls, text] = STOPPED[s] || ["r", s]; if (cls === "r") errors.push(label + " is not running"); return light(label, cls, text); }
    return bad ? light(label, "a", "old config", "Runs with the config before the one that failed") : light(label, "g", "running");
  };

  const recs = CONFIG_APPS.map(([app]) => [app, state(app + "-reconciler")]), down = recs.filter(([, s]) => s && s !== "active").map(([app]) => app);
  if (down.length) errors.push("Reconciler not running: " + down.join(", "));
  out.push(recs.some(([, s]) => !s) ? light("Reconcilers", "m", "no report") : down.length ? light("Reconcilers", "r", down.length + " of " + recs.length + " down") : light("Reconcilers", "g", "running"));
  out.push(running("haproxy", "haproxy", "haproxy"), running("keepalived", "keepalived", "keepalived"), running("nginx", "nginx", "nginx"));

  const rules = status.reconcilers.find((x) => x.node === n.node_id && x.app === "iptables"), checked = state("iptables-reconciler");
  if (rules && rules.status !== "ok") { out.push(light("Firewall", "r", "failed")); errors.push("Firewall config: " + (rules.error || rules.status)); }
  else if (!rules || !checked) out.push(light("Firewall", "m", "no report"));
  else out.push(checked === "active" ? light("Firewall", "g", "active") : light("Firewall", "a", "not checked", "Its reconciler does not run"));

  out.push(running("DHCP", "kea"), running("etcd", "etcd"), running("k3s", "k3s"));
  const db = status.database, m = db && db[n.node_id];
  if (!db) out.push(light("Postgres", "m", "unknown", "Patroni does not answer"));
  else if (!m) { out.push(light("Postgres", "r", "not a member")); errors.push("Postgres: Patroni does not list this node"); }
  else if (["running", "streaming"].includes(m.state)) out.push(light("Postgres", "g", status.vips.internal === n.node_id ? "leader" : "replica"));
  else { out.push(light("Postgres", "r", m.state || "unknown")); errors.push("Postgres: " + (m.state || "unknown state")); }
  out.push(diskLight(all.disk, errors), backupLight(all.backup, errors), buildLight(n, status));
  for (const [key, label] of [["external", "External VIP"], ["internal", "Internal VIP"]]) {
    const holder = status.vips[key];
    out.push(holder === n.node_id ? light(label, "g", "held here") : light(label, "m", holder ? "standby" : "unknown", holder ? "Held by " + holder : ""));
  }
  return [out, errors];
}


// The appliance build of an admin node: the hash of the repository it was installed from. An upgrade goes one admin
// node at a time, so the builds differ until the last node is done. A node that is down does not count.
function buildLight(n, status) {
  const ok = (s) => s && s.fresh && s.state === "ok" && s.detail && s.detail.build;
  const mine = (status.services[n.node_id] || {}).build;
  if (!mine || !mine.fresh) return light("Build", "m", "no report");
  if (!ok(mine)) return light("Build", "m", mine.state === "none" ? "not recorded" : "unknown", mine.state === "none" ? "Recorded at the end of the next install run" : (mine.detail || {}).error || "");
  const b = mine.detail.build, other = Object.entries(status.services).filter(([id, s]) => id !== n.node_id && ok(s.build) && s.build.detail.build !== b).map(([id]) => id);
  if (other.length) return light("Build", "a", b.slice(0, 12), "Build " + b + ". " + other.join(", ") + " run another build. Upgrade the admin nodes one at a time until all run one build.");
  return light("Build", "g", b.slice(0, 12), "Build " + b);
}

// How full the disks of an admin node are (reconciler/node_sync.py disk_state): low at 80% used, full at 90%. etcd and
// Postgres stop writing on a full disk, and the backup script stops before 90%.
function diskLight(s, errors) {
  if (!s || !s.fresh) return light("Disk", "m", "no report");
  const d = s.detail || {}, mounts = d.mounts || [];
  if (!["ok", "low", "full"].includes(s.state) || !mounts.length) { errors.push("Disk report: " + (d.error || s.state)); return light("Disk", "a", "unknown"); }
  const worst = mounts.reduce((a, b) => (b.used_pct > a.used_pct ? b : a));
  const title = mounts.map((m) => m.path + " " + m.used_pct + "% used, " + size(m.avail) + " free").join("\n");
  if (s.state !== "ok") errors.push(worst.path + " is " + worst.used_pct + "% used, " + size(worst.avail) + " free");
  return light("Disk", s.state === "full" ? "r" : s.state === "low" ? "a" : "g", worst.used_pct + "% used", title);
}

// The last backup of an admin node (docs/backup-restore.md). The timer runs once a day, so a backup older than
// 26 hours means a missed run.
function backupLight(s, errors) {
  if (!s || !s.fresh) return light("Backup", "m", "no report");
  const d = s.detail || {};
  if (s.state === "none") return light("Backup", "m", "none yet", "The first backup runs at the next timer run, 02:30 by default");
  if (s.state === "failed") { errors.push("Backup failed at " + (d.step || "?") + ": " + (d.error || "no error text")); return light("Backup", "r", "failed", d.at ? "At " + d.at : ""); }
  if (s.state !== "ok") { errors.push("Backup status: " + (d.error || s.state)); return light("Backup", "a", "unknown"); }
  const old = d.at && Date.now() - new Date(d.at) > 26 * 3600 * 1000;
  const title = [d.dir, d.bytes && (Number(d.bytes) / 2 ** 20).toFixed(1) + " MiB", d.kept && d.kept + " kept"].filter(Boolean).join(", ");
  if (old) errors.push("The last backup is from " + ago(d.at) + ". Check k8s-appliance-backup.timer");
  return light("Backup", old ? "a" : "g", ago(d.at), title);
}

// One card for every node, worker or admin. Every card has the same rows in the same order: the hardware the node
// reported and, in the 7th row, what it runs (software is [label, text]). A fact the node did not report shows a dash.
// kind is "worker" or "admin", state is [text, colour], sub is [left text, address].
function nodeCardOf(kind, name, url, state, sub, f, mac, vendor, software, seenAt) {
  const list = el("dl");
  const facts = [["MAC", mac], ["Model", f.model], ["CPU", f.cpu_cores && f.cpu_cores + " cores" + (f.cpu_mhz ? ", " + (f.cpu_mhz / 1000).toFixed(1) + " GHz" : "")],
    ["Arch", f.arch], ["Memory", f.memory_bytes && size(f.memory_bytes)], ["GPU", gpus(f)], software, ["Storage", storage(f.disks)]];
  for (const [k, v] of facts) { const dd = el("dd", "", v || "\u2013"); if (v) dd.title = v; if (k === "MAC") { dd.className = "mono"; dd.title = [vendor, ...(f.other_macs || [])].filter(Boolean).join(", "); } list.append(el("dt", "", k), dd); }
  return el("article", "node " + kind + " " + state[1], el("div", "top", cardTitle(name, url), pill(state[0], state[1])),
    el("p", "sub", el("span", "", sub[0]), el("span", "mono", sub[1] || "no address")), list, el("p", "seen", "Seen " + ago(seenAt)));
}

function workerCard(n) {
  const f = n.hw_facts || {}, hits = n.pool_matches || [];
  return nodeCardOf("worker", nodeName(n), nodeUrl(n), workerState(n),
    [waiting(n) ? (hits.length ? "fits " + hits.join(", ") : "fits no pool") : n.pool + " pool", f.ip], f, n.current_mac, n.vendor,
    ["Image", imageOf(n)], n.last_seen_at);
}

// [text, colour] of an admin node from its service reports (components). No report: grey. A problem: red.
function adminState(n, status) {
  const [, errors] = components(n, status);
  if (!Object.keys(status.services[n.node_id] || {}).length) return ["No report", "m"];
  return errors.length ? [errors.length + (errors.length === 1 ? " problem" : " problems"), "r"] : ["Healthy", "g"];
}

// An admin node reports its hardware through its k8s-node-sync. Its 7th row is the operating system.
function adminCard(n, status) {
  return nodeCardOf("admin", n.hostname, adminUrl(n), adminState(n, status), ["admin node", n.internal_ip], n.hw_facts || {},
    n.mac, n.vendor, ["OS", (n.hw_facts || {}).os], n.seen_at);
}

// Tabs that filter workers by pool. render(list, pool, moved) draws the cards. moved is false on a refresh.
function poolTabs(bar, render) {
  let nodes = [], names = [], pool = null;
  const draw = (moved) => {
    const focused = bar.contains(document.activeElement);
    bar.replaceChildren(...[null, ...names].map((name) => {
      const t = el("button", "", name || "All worker nodes", el("span", "count", String(name ? nodes.filter((n) => n.pool === name).length : nodes.length)));
      t.type = "button"; t.setAttribute("role", "tab"); t.setAttribute("aria-selected", String(name === pool)); t.setAttribute("aria-controls", "workers");
      t.tabIndex = name === pool ? 0 : -1; t.onclick = () => choose(name); return t;
    }));
    if (focused) bar.querySelector("[aria-selected=true]").focus();
    render(pool ? nodes.filter((n) => n.pool === pool) : nodes, pool, moved);
  };
  const choose = (name) => { pool = name; draw(true); bar.querySelector("[aria-selected=true]").focus(); };
  bar.onkeydown = (ev) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key], all = [null, ...names];
    if (!step) return;
    ev.preventDefault(); choose(all[(all.indexOf(pool) + step + all.length) % all.length]);
  };
  return (list, poolNames) => { nodes = list; names = poolNames; if (!names.includes(pool)) pool = null; draw(false); };
}

// Sign-in, sign-out and the first load. onSignedIn loads the page data. It runs again every refreshSeconds.
function start(onSignedIn, refreshSeconds) {
  $("login").onsubmit = async (ev) => {
    ev.preventDefault(); say("");
    const f = ev.target;
    try {
      const r = await api("POST", "/api/login", { username: f.username.value, password: f.password.value });
      f.password.value = ""; show(true, r); await onSignedIn();
    } catch (e) { say(e.message, "err"); }
  };
  $("logout").onclick = async () => { await api("POST", "/api/logout"); show(false); };
  (async () => {
    try { const me = await api("GET", "/api/me"); show(true, me); await onSignedIn(); }
    catch (e) { show(false); }
  })();
  if (refreshSeconds) setInterval(() => { if (!$("main").hidden) onSignedIn().catch(() => {}); }, refreshSeconds * 1000);
}
