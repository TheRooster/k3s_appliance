"use strict";

const APP_STATE = { idle: "m", deploying: "a", deployed: "g", failed: "r", deleting: "a" };

const CONFIG_APPS = [["haproxy", "haproxy"], ["keepalived", "keepalived"], ["nginx", "nginx"], ["iptables", "Firewall"]];

function ago(iso) {
  const s = Math.max(0, (Date.now() - new Date(iso)) / 1000);
  if (!iso || isNaN(s)) return "never";
  if (s < 90) return "just now";
  const [n, unit] = s < 5400 ? [s / 60, "min"] : s < 129600 ? [s / 3600, "h"] : [s / 86400, "days"];
  return Math.round(n) + " " + unit + " ago";
}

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
  for (const [key, label] of [["external", "External VIP"], ["internal", "Internal VIP"]]) {
    const holder = status.vips[key];
    out.push(holder === n.node_id ? light(label, "g", "held here") : light(label, "m", holder ? "standby" : "unknown", holder ? "Held by " + holder : ""));
  }
  return [out, errors];
}

function adminCard(n, status) {
  const [lights, errors] = components(n, status);
  const card = el("article", "admin", el("div", "top", el("h3", "", n.hostname), el("span", "mono", n.internal_ip)), el("div", "lights", ...lights));
  for (const e of errors) card.append(el("p", "err", e));
  return card;
}

const size = (bytes) => { const g = bytes / 2 ** 30; return g >= 1000 ? (g / 1024).toFixed(1) + " TiB" : Math.round(g) + " GiB"; };

// Whole disks only, equal ones counted together. Partitions and volumes are on the admin page.
function storage(disks) {
  const groups = new Map();
  for (const d of (disks || []).filter((x) => (x.kind || "disk") === "disk")) {
    const key = (d.size_bytes ? size(d.size_bytes) : d.name) + (d.rotational === false ? " SSD" : d.rotational === true ? " HDD" : "");
    groups.set(key, (groups.get(key) || 0) + 1);
  }
  return [...groups].map(([key, n]) => (n > 1 ? n + " \u00d7 " : "") + key).join(", ");
}

function gpus(f) { return (f.gpus || []).filter((g) => g.discrete).map((g) => ((g.model || "").match(/\[(.+)\]/) || [])[1] || g.model || g.make || "unnamed").join(", "); }

function workerState(n) {
  if (n.status === "lost") return ["Lost", "r", 0];
  if (n.k8s_ready === false) return ["Not ready", "a", 1];
  if (n.k8s_ready === true) return ["Ready", "g", 4];
  return n.status === "pre_config" ? ["Pre-config set", "b", 3] : ["Not joined", "a", 2];
}

// Every card has the same rows in the same order. A fact the node did not report shows a dash.
function workerCard(n) {
  const f = n.hw_facts || {}, [text, cls] = workerState(n), list = el("dl");
  const facts = [["Model", f.model], ["CPU", f.cpu_cores && f.cpu_cores + " cores" + (f.cpu_mhz ? ", " + (f.cpu_mhz / 1000).toFixed(1) + " GHz" : "")],
    ["Arch", f.arch], ["Memory", f.memory_bytes && size(f.memory_bytes)], ["GPU", gpus(f)], ["Storage", storage(f.disks)]];
  for (const [k, v] of facts) { const dd = el("dd", "", v || "\u2013"); if (v) dd.title = v; list.append(el("dt", "", k), dd); }
  const name = el("h3", "", nodeName(n)); name.title = nodeName(n);
  return el("article", "worker " + cls, el("div", "top", name, pill(text, cls)),
    el("p", "sub", n.pool + " pool", el("span", "mono", f.ip || "no address")), list, el("p", "seen", "Seen " + ago(n.last_seen_at)));
}

// The arrows move by one screen of cards. The count and the arrows follow the scroll position.
const track = $("workers");
function turn() {
  const cards = [...track.children].filter((c) => c.matches("article")), box = track.getBoundingClientRect();
  const seen = cards.map((c, i) => [c.getBoundingClientRect(), i + 1]).filter(([r]) => r.left > box.left - r.width / 2 && r.right < box.right + r.width / 2).map(([, i]) => i);
  $("worker-range").textContent = seen.length && seen.length < cards.length ? (seen.length > 1 ? seen[0] + "\u2013" + seen[seen.length - 1] : seen[0]) + " of " + cards.length : "";
  const room = track.scrollWidth - track.clientWidth;
  $("prev").hidden = $("next").hidden = room < 2;
  $("prev").disabled = track.scrollLeft < 2; $("next").disabled = track.scrollLeft > room - 2;
}
const page = (way) => track.scrollBy({ left: way * (track.clientWidth + 12), behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
$("prev").onclick = () => page(-1);
$("next").onclick = () => page(1);
track.addEventListener("scroll", turn, { passive: true });
addEventListener("resize", turn);

const lbReason = (s) => [s.reason, s.message].filter(Boolean).join(": ");

// The address of each load balancer Service of the app with its ports, or why it has none.
function appRow(a, services) {
  const state = tdNode(pill(a.state, APP_STATE[a.state] || "m")), ips = el("td");
  if (a.message) state.append(el("small", "", a.message));
  for (const s of services) {
    const line = s.address ? el("div", "", el("span", "mono", s.address), el("small", "", "ports " + s.listeners.map((l) => l.port).join(", "))) :
      el("div", "", pill(s.state, s.state === "refused" ? "r" : "m"), el("small", "", lbReason(s)));
    line.title = s.namespace + "/" + s.name; ips.append(line);
  }
  if (!services.length) ips.append("\u2013");
  return el("tr", "", td(a.name), td(a.pool || "whole cluster", "when"), state, ips);
}

// The pool tabs filter the cards. pool null is every worker.
let fleet = [], poolNames = [], pool = null;

function choose(name) { pool = name; showWorkers(0); $("pool-tabs").querySelector("[aria-selected=true]").focus(); }

function showTabs() {
  const bar = $("pool-tabs"), focused = bar.contains(document.activeElement);
  bar.replaceChildren(...[null, ...poolNames].map((name) => {
    const t = el("button", "", name || "All workers", el("span", "count", String(name ? fleet.filter((n) => n.pool === name).length : fleet.length)));
    t.type = "button"; t.setAttribute("role", "tab"); t.setAttribute("aria-selected", String(name === pool)); t.setAttribute("aria-controls", "workers");
    t.tabIndex = name === pool ? 0 : -1; t.onclick = () => choose(name); return t;
  }));
  if (focused) bar.querySelector("[aria-selected=true]").focus();
}
$("pool-tabs").onkeydown = (ev) => {
  const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key], names = [null, ...poolNames];
  if (!step) return;
  ev.preventDefault(); choose(names[(names.indexOf(pool) + step + names.length) % names.length]);
};

// A refresh passes the scroll position it found, so the cards stay where they are.
function showWorkers(at) {
  showTabs();
  const list = pool ? fleet.filter((n) => n.pool === pool) : fleet;
  $("worker-count").textContent = list.length ? list.filter((n) => n.k8s_ready === true).length + " of " + list.length + " ready" : "";
  track.replaceChildren(...(list.length ? list.map(workerCard) :
    [el("p", "note", pool ? "Pool " + pool + " has no worker." : "No configured worker yet. Set up a discovered node on the admin page.")]));
  track.scrollTo({ left: at, behavior: "instant" }); turn();
}

async function load() {
  const [admins, workers, status, lbs, { apps }] = await Promise.all([
    api("GET", "/api/admin-nodes"), api("GET", "/api/nodes"), api("GET", "/api/status"), api("GET", "/api/load-balancers"),
    api("GET", "/api/apps")]);

  $("admins").replaceChildren(...admins.nodes.map((n) => adminCard(n, status)));

  // A node that waits for its pre-config is no worker yet. It is on the admin page.
  fleet = workers.nodes.filter((n) => n.status !== "pre_config" || n.pre_config);
  // Problems first, so a lost node is never off to the side.
  fleet.sort((a, b) => workerState(a)[2] - workerState(b)[2] || nodeName(a).localeCompare(nodeName(b), undefined, { numeric: true }));
  poolNames = status.pools.map((p) => p.name);
  if (!poolNames.includes(pool)) pool = null;
  showWorkers(track.scrollLeft);

  const d = workers.discovery;
  $("discovery").hidden = d.pending < d.max_pending;
  $("discovery").textContent = "Discovery is full: " + d.pending + " nodes wait for pre-config, and new nodes are refused. Set them up or deprovision them on the admin page.";

  $("app-count").textContent = apps.length ? apps.filter((a) => a.state === "deployed").length + " of " + apps.length + " deployed" : "";
  $("apps").replaceChildren(...apps.map((a) => appRow(a, lbs.services.filter((s) => s.app === a.name))));
  finish($("apps"), "No app. Add one on the apps page.");
  // A Service made outside the apps page belongs to no row above.
  const others = lbs.services.filter((s) => !s.app);
  $("other-lbs").textContent = others.length ? "Load balancers outside an app: " +
    others.map((s) => s.namespace + "/" + s.name + " (" + (s.address || s.state + (lbReason(s) ? ", " + lbReason(s) : "")) + ")").join("; ") : "";
}

start(load, 15);
