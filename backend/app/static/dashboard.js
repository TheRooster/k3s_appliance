"use strict";

const APP_STATE = { idle: "m", deploying: "a", deployed: "g", failed: "r", deleting: "a" };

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
    line.title = s.namespace + "/" + s.name + s.listeners.map((l) => ", " + l.port + " \u2192 NodePort " + l.node_port).join(""); ips.append(line);
  }
  if (!services.length) ips.append("\u2013");
  return el("tr", "", td(a.name), td(a.pool || "whole cluster", "when"), state, ips);
}

const showTabs = poolTabs($("pool-tabs"), (list, pool, moved) => {
  // A refresh keeps the scroll position.
  const at = moved ? 0 : track.scrollLeft;
  $("worker-count").textContent = list.length ? list.filter((n) => n.k8s_ready === true).length + " of " + list.length + " ready" : "";
  track.replaceChildren(...(list.length ? list.map(workerCard) :
    [el("p", "note", pool ? "Pool " + pool + " has no worker." : "No configured worker yet. Set up a waiting node on the nodes page.")]));
  track.scrollTo({ left: at, behavior: "instant" }); turn();
});

async function load() {
  const [admins, workers, status, lbs, { apps }] = await Promise.all([
    api("GET", "/api/admin-nodes"), api("GET", "/api/nodes"), api("GET", "/api/status"), api("GET", "/api/load-balancers"),
    api("GET", "/api/apps")]);

  $("admins").replaceChildren(...admins.nodes.map((n) => adminCard(n, status)));

  // A node that waits for its pre-config is no worker yet. It is on the nodes page.
  showTabs(workers.nodes.filter((n) => !waiting(n)).sort(byState), status.pools.map((p) => p.name));

  const d = workers.discovery;
  $("discovery").hidden = d.pending < d.max_pending;
  $("discovery").textContent = "Discovery is full: " + d.pending + " nodes wait for pre-config, and new nodes are refused. Set them up or deprovision them on the nodes page.";

  $("app-count").textContent = apps.length ? apps.filter((a) => a.state === "deployed").length + " of " + apps.length + " deployed" : "";
  $("apps").replaceChildren(...apps.map((a) => appRow(a, lbs.services.filter((s) => s.app === a.name))));
  finish($("apps"), "No app. Add one on the apps page.");
  // A Service made outside the apps page belongs to no row above.
  const others = lbs.services.filter((s) => !s.app);
  $("other-lbs").textContent = others.length ? "Load balancers outside an app: " +
    others.map((s) => s.namespace + "/" + s.name + " (" + (s.address || s.state + (lbReason(s) ? ", " + lbReason(s) : "")) + ")").join("; ") : "";
}

start(load, 15);
