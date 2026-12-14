"use strict";

const LB_STATE = { active: "g", refused: "r", ignored: "m" };

async function load() {
  const [admins, workers, status, lbs] = await Promise.all([
    api("GET", "/api/admin-nodes"), api("GET", "/api/nodes"), api("GET", "/api/status"), api("GET", "/api/load-balancers")]);

  $("admin-count").textContent = admins.nodes.length;
  $("admin-lamps").replaceChildren(...admins.nodes.map((n) => lamp(n.hostname, n.internal_ip, "green")));
  const rows = $("admins"); rows.replaceChildren();
  for (const n of admins.nodes) {
    const tr = document.createElement("tr");
    tr.append(td(n.hostname), td(n.internal_ip, "mono"), when(n.joined_at)); rows.append(tr);
  }
  finish(rows, "No admin node.");

  const d = workers.discovery, full = d.pending >= d.max_pending;
  $("disc-count").textContent = d.pending + " / " + d.max_pending;
  $("meter-fill").style.width = Math.min(100, 100 * d.pending / d.max_pending) + "%";
  $("meter").className = "meter" + (full ? " full" : "");
  $("discovery").textContent = "Nodes waiting for pre-config. " + d.new_last_hour + " new in the last hour." +
    (full ? " Discovery is full: new nodes are refused until rows are deprovisioned." : "");
  $("discovery").className = full ? "err" : "";
  const ready = workers.nodes.filter((n) => n.k8s_ready === true).length;
  $("worker-count").textContent = workers.nodes.length ? ready + " of " + workers.nodes.length + " Ready" : "0";
  $("worker-lamps").replaceChildren(...workers.nodes.map((n) => lamp(nodeName(n), nodeStatus(n)[0], lampColour(n))));
  const body = $("nodes"); body.replaceChildren();
  for (const n of workers.nodes) {
    const f = n.hw_facts || {}, tr = document.createElement("tr");
    const [st, sc] = nodeStatus(n), [cl, cc] = clusterState(n);
    const state = tdNode(pill(st, sc)); state.append(pill(cl, cc));
    tr.append(td(nodeName(n), n.hostname ? "" : "mono"), td(n.pool), td(f.ip || "", "mono"), td(hardware(f), "hw"), state, when(n.last_seen_at));
    body.append(tr);
  }
  finish(body, "No worker has been discovered yet. Power on a node set to boot from the network.");

  const pools = $("pools"); pools.replaceChildren();
  for (const p of status.pools) { const tr = document.createElement("tr"); tr.append(td(p.name), td(p.nodes), td(p.apps)); pools.append(tr); }
  if (status.cluster_apps) { const tr = document.createElement("tr"); tr.append(td("whole cluster"), td(""), td(status.cluster_apps)); pools.append(tr); }
  finish(pools, "No pool.");

  const lb = $("lbs"); lb.replaceChildren();
  for (const s of lbs.services) {
    const tr = document.createElement("tr");
    tr.append(td(s.namespace + "/" + s.name, "mono"), td(s.app || ""), tdNode(pill(s.state, LB_STATE[s.state] || "m")), td(s.address || "", "mono"),
      td(s.listeners.map((l) => l.port).join(", "), "mono"), td((s.reason ? s.reason + ": " : "") + (s.message || ""), "pre"));
    lb.append(tr);
  }
  finish(lb, "No Service of type LoadBalancer.");
  const bad = lbs.haproxy.filter((h) => h.status !== "ok");
  $("lb-haproxy").textContent = bad.length ? "haproxy is not in sync on " + bad.map((h) => h.node).join(", ") + (bad[0].error ? ": " + bad[0].error : "") + "." :
    lbs.haproxy.length ? "haproxy is in sync on " + lbs.haproxy.map((h) => h.node).join(" and ") + "." : "";
  $("lb-haproxy").className = bad.length ? "note err" : "note";

  const rec = $("reconcilers"); rec.replaceChildren();
  for (const r of status.reconcilers) {
    const tr = document.createElement("tr");
    tr.append(td(r.app), td(r.node), tdNode(pill(r.status, r.status === "ok" ? "g" : "r")), when(r.applied_at), td(r.error || "", "pre"));
    rec.append(tr);
  }
  finish(rec, "No reconciler has reported yet.");

  const ops = $("ops"); ops.replaceChildren();
  const add = (kind, node, state, text) => {
    const tr = document.createElement("tr");
    tr.append(td(kind), td(node), tdNode(pill(state, stateCls(state))), td(text || "", "pre")); ops.append(tr);
  };
  for (const r of workers.ops) add(r.kind === "relabel_worker" ? "Relabel worker" : "Remove worker", r.name, r.state, r.message || r.progress);
  for (const r of admins.ops) add("Remove admin node", r.node_id, r.state, r.message || r.progress);
  for (const r of admins.joins) add("Join admin node", (r.hostname || "") + " " + r.address, r.state, r.message || r.progress);
  finish(ops, "None in the last 24 hours.");
}

start(load, 15);
