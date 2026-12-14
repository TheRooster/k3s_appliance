"use strict";
let poolList = [];

const LB_STATE = { active: "g", refused: "r", ignored: "m" };

const APP_STATE = { idle: "m", deploying: "a", deployed: "g", failed: "r", deleting: "a" };
const MANIFEST_STATE = { applied: "g", invalid: "r", checking: "a", deleting: "a" };
let editingManifest = null, deletingTarget = null, appTimer = null;

const pending = (a) => a.state === "deploying" || a.state === "deleting" || a.manifests.some((m) => m.state === "checking" || m.state === "deleting");

function stateCell(state, colours, message) {
  const c = tdNode(pill(state, colours[state] || "m"));
  if (message) { const s = document.createElement("small"); s.className = "pre"; s.textContent = message; c.append(s); }
  return c;
}

async function loadApps() {
  const [{ apps }, lbs] = await Promise.all([api("GET", "/api/apps"), api("GET", "/api/load-balancers")]);
  const body = $("apps"); body.replaceChildren();
  for (const a of apps) {
    const busy = pending(a), tr = document.createElement("tr"), act = td("", "acts");
    act.append(btn("Deploy", "", () => deployApp(a), busy || !a.manifests.length), btn("Add manifest", "", () => openManifest(a, null), busy),
      btn("Delete", "danger", () => askDelete(a, null), a.state === "deleting"));
    tr.append(td(a.name, "mono"), td(a.pool || "whole cluster"), stateCell(a.state, APP_STATE, a.message), td(a.manifests.length + " manifests"), act); body.append(tr);
    a.manifests.forEach((m, i) => {
      const row = document.createElement("tr"), ma = td("", "acts");
      ma.append(btn("Edit", "", () => openManifest(a, m.name), busy), btn("Up", "", () => moveManifest(a, i, -1), busy || i === 0),
        btn("Down", "", () => moveManifest(a, i, 1), busy || i === a.manifests.length - 1), btn("Delete", "danger", () => askDelete(a, m), m.state === "deleting"));
      row.append(td("\u21b3 " + m.name, "mono"), td(""), stateCell(m.state, MANIFEST_STATE, m.message), td("step " + (i + 1)), ma); body.append(row);
    });
    // The configuration of the load balancers of this app: where each Service port is published and where it goes.
    for (const s of lbs.services.filter((x) => x.app === a.name)) {
      const row = document.createElement("tr");
      const ports = s.listeners.map((l) => l.address + ":" + l.port + " \u2192 NodePort " + l.node_port).join("; ");
      row.append(td("\u21b3 load balancer " + s.name, "mono"), td(a.pool || "whole cluster"), stateCell(s.state, LB_STATE, s.reason ? s.reason + ": " + (s.message || "") : ""),
        td(ports || "no address", "mono"), td("")); body.append(row);
    }
  }
  finish(body, "No app.");
  // Applies, deploys and deletes run in the join service. Look again every 3 seconds until none is pending.
  clearTimeout(appTimer);
  if (apps.some(pending)) appTimer = setTimeout(() => loadApps().catch(() => {}), 3000);
}

function hideForms() { for (const id of ["app-form", "manifest-form", "delete-form"]) $(id).hidden = true; }

$("add-app").onclick = () => {
  hideForms(); const f = $("app-form"), sel = $("app-pool"); f.hidden = false; f.name.value = ""; sel.replaceChildren();
  for (const [value, text] of [["", "whole cluster"], ...poolList.map((p) => [p.name, p.name])]) { const o = document.createElement("option"); o.value = value; o.textContent = text; sel.append(o); }
  f.scrollIntoView({ block: "nearest" });
};
$("app-cancel").onclick = () => { $("app-form").hidden = true; };
$("app-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, name = f.name.value.trim();
  try { await api("POST", "/api/apps", { name, pool: f.pool.value || null }); f.hidden = true; say("App " + name + " created. Add its manifests.", "ok"); await loadApps(); }
  catch (e) { say(e.message, "err"); }
};

async function deployApp(a) {
  say("");
  try { await api("POST", "/api/apps/" + encodeURIComponent(a.name) + "/deploy"); say("Deploy of " + a.name + " started. The manifests apply in order.", "ok"); await loadApps(); }
  catch (e) { say(e.message, "err"); }
}

async function moveManifest(a, i, step) {
  say(""); const names = a.manifests.map((m) => m.name); [names[i], names[i + step]] = [names[i + step], names[i]];
  try { await api("POST", "/api/apps/" + encodeURIComponent(a.name) + "/order", { names }); await loadApps(); }
  catch (e) { say(e.message, "err"); }
}

async function openManifest(app, name) {
  hideForms(); const f = $("manifest-form"); f.hidden = false;
  editingManifest = { app: app.name, name };
  $("manifest-title").textContent = name ? "Manifest " + name + " of " + app.name : "New manifest of " + app.name;
  f.name.value = name || ""; f.name.disabled = !!name; f.content.value = "";
  if (name) {
    try { const { manifest } = await api("GET", "/api/apps/" + encodeURIComponent(app.name) + "/manifests/" + encodeURIComponent(name)); f.content.value = manifest.content; }
    catch (e) { say(e.message, "err"); }
  }
  f.scrollIntoView({ block: "nearest" });
}
$("manifest-cancel").onclick = () => { $("manifest-form").hidden = true; };
$("manifest-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, name = editingManifest.name || f.name.value.trim();
  try {
    await api("PUT", "/api/apps/" + encodeURIComponent(editingManifest.app) + "/manifests/" + encodeURIComponent(name), { content: f.content.value });
    f.hidden = true; say("Manifest " + name + " saved. The dry run and the apply run now.", "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); }
};

function askDelete(app, manifest) {
  hideForms(); deletingTarget = { app: app.name, manifest: manifest && manifest.name };
  $("delete-objects").checked = false; $("delete-form").hidden = false;
  $("delete-title").textContent = manifest ? "Delete manifest " + manifest.name + " of " + app.name : "Delete app " + app.name;
  $("delete-text").textContent = manifest
    ? "The manifest leaves the appliance. The objects it applied stay in the cluster unless you tick the box."
    : "The app and its manifests leave the appliance. The objects stay in the cluster unless you tick the box. With the box ticked they are deleted in reverse order of the manifests.";
  $("delete-form").scrollIntoView({ block: "nearest" });
}
$("delete-cancel").onclick = () => { $("delete-form").hidden = true; };
$("delete-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const d = deletingTarget, objects = $("delete-objects").checked, what = d.manifest ? "Manifest " + d.manifest : "App " + d.app;
  const path = "/api/apps/" + encodeURIComponent(d.app) + (d.manifest ? "/manifests/" + encodeURIComponent(d.manifest) : "");
  try {
    await api("DELETE", path + (objects ? "?objects=true" : ""));
    $("delete-form").hidden = true; say(what + (objects ? " is being deleted with its objects" : " deleted"), "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); }
};


async function load() {
  poolList = (await api("GET", "/api/pools")).pools;
  await loadApps();
}

start(load);
