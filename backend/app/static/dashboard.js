"use strict";

const APP_STATE = { idle: "m", deploying: "a", deployed: "g", failed: "r", deleting: "a" };

// The common node card, with the service lights and their problems in place of the hardware rows. The node page and the
// nodes page show the hardware.
function adminStatusCard(n, status) {
  const [lights, errors] = components(n, status), card = adminCard(n, status);
  card.querySelector("dl").replaceWith(el("div", "lights", ...lights), ...errors.map((e) => el("p", "err", e)));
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
    readOr("AdminNode", "/api/admin-nodes", { nodes: [], joins: [], ops: [] }), readOr("Node", "/api/nodes", { nodes: [], ops: [] }),
    readOr("Status", "/api/status", EMPTY_STATUS), readOr("LoadBalancer", "/api/load-balancers", { services: [], haproxy: {} }),
    readOr("App", "/api/apps", { apps: [] })]);

  $("admins").replaceChildren(...admins.nodes.map((n) => adminStatusCard(n, status)));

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
