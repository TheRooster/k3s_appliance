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
const PAGES = [["/ui/", "Dashboard"], ["/ui/apps/", "Apps"], ["/ui/pools/", "Pools"], ["/ui/nodes/", "Nodes"]];
const LOGO = '<svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true"><g fill="none" stroke="#fff" stroke-width="1.5"><rect x="1" y="2" width="20" height="5" rx="1.5"/><rect x="1" y="9" width="20" height="5" rx="1.5"/><rect x="1" y="16" width="20" height="5" rx="1.5"/></g><circle cx="17" cy="4.5" r="1.3" fill="#3fbf6f"/><circle cx="17" cy="11.5" r="1.3" fill="#3fbf6f"/><circle cx="17" cy="18.5" r="1.3" fill="#e6a23c"/></svg>';
$("top").innerHTML = '<div class="wrap"><h1>' + LOGO + 'K8S Appliance</h1><nav>' + PAGES.map(([url, name], i) =>
  '<a href="' + url + '"' + (i ? ' class="auth" hidden' : "") + (url === location.pathname ? ' aria-current="page"' : "") + ">" + name + "</a>").join("") +
  '</nav><div class="who"><a href="#login" id="login-link" hidden>Login</a><span id="who" class="auth" hidden></span><button id="logout" class="auth" hidden>Sign out</button></div></div>';
$("login").innerHTML = '<h2>Sign in</h2><label>User <input id="login-user" name="username" autocomplete="username" required></label>' +
  '<label>Password <input id="login-pass" name="password" type="password" autocomplete="current-password" required></label><button class="primary">Sign in</button>';
$("login-link").onclick = (ev) => { ev.preventDefault(); $("login-user").focus(); };

function show(signedIn, user) {
  $("login").hidden = signedIn; $("main").hidden = !signedIn; $("login-link").hidden = signedIn;
  for (const e of document.querySelectorAll("header .auth")) e.hidden = !signedIn;
  if (signedIn) $("who").textContent = user || "";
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

// Every card has the same rows in the same order. A fact the node did not report shows a dash.
function workerCard(n) {
  const f = n.hw_facts || {}, hits = n.pool_matches || [], [text, cls] = workerState(n), list = el("dl");
  const facts = [["MAC", n.current_mac], ["Model", f.model], ["CPU", f.cpu_cores && f.cpu_cores + " cores" + (f.cpu_mhz ? ", " + (f.cpu_mhz / 1000).toFixed(1) + " GHz" : "")],
    ["Arch", f.arch], ["Memory", f.memory_bytes && size(f.memory_bytes)], ["GPU", gpus(f)], ["Storage", storage(f.disks)]];
  for (const [k, v] of facts) { const dd = el("dd", "", v || "\u2013"); if (v) dd.title = v; if (k === "MAC") { dd.className = "mono"; dd.title = [n.vendor, ...(f.other_macs || [])].filter(Boolean).join(", "); } list.append(el("dt", "", k), dd); }
  const name = el("h3", "", nodeName(n)); name.title = nodeName(n);
  return el("article", "worker " + cls, el("div", "top", name, pill(text, cls)),
    el("p", "sub", el("span", "", waiting(n) ? (hits.length ? "fits " + hits.join(", ") : "fits no pool") : n.pool + " pool"), el("span", "mono", f.ip || "no address")), list, el("p", "seen", "Seen " + ago(n.last_seen_at)));
}

// Tabs that filter workers by pool. render(list, pool, moved) draws the cards. moved is false on a refresh.
function poolTabs(bar, render) {
  let nodes = [], names = [], pool = null;
  const draw = (moved) => {
    const focused = bar.contains(document.activeElement);
    bar.replaceChildren(...[null, ...names].map((name) => {
      const t = el("button", "", name || "All workers", el("span", "count", String(name ? nodes.filter((n) => n.pool === name).length : nodes.length)));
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
      f.password.value = ""; show(true, r.user); await onSignedIn();
    } catch (e) { say(e.message, "err"); }
  };
  $("logout").onclick = async () => { await api("POST", "/api/logout"); show(false); };
  (async () => {
    try { const me = await api("GET", "/api/me"); show(true, me.user); await onSignedIn(); }
    catch (e) { show(false); }
  })();
  if (refreshSeconds) setInterval(() => { if (!$("main").hidden) onSignedIn().catch(() => {}); }, refreshSeconds * 1000);
}
