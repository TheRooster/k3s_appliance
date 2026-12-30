"use strict";
let poolList = [], namespaceList = [];

const APP_STATE = { idle: "m", deploying: "a", deployed: "g", failed: "r", deleting: "a" };
const MANIFEST_STATE = { applied: "g", invalid: "r", checking: "a", deleting: "a" };
let deletingTarget = null, appTimer = null, shown = "";
const opened = new Set();     // the apps whose manifests are shown

const pending = (a) => a.state === "deploying" || a.state === "deleting" || a.manifests.some((m) => m.state === "checking" || m.state === "deleting");
const url = (app, name) => "/api/apps/" + encodeURIComponent(app) + (name ? "/manifests/" + encodeURIComponent(name) : "");

function stateCell(state, colours, message) {
  const c = tdNode(pill(state, colours[state] || "m"));
  if (message) c.append(el("small", "pre", message));
  return c;
}

// One line for each manifest, in the order of a deploy.
function manifestTable(a, busy) {
  const body = el("tbody"), head = el("tr");
  for (const h of ["Step", "Manifest", "Type", "State", ""]) head.append(el("th", "", h));
  const table = el("table", "stack", el("thead", "", head), body);
  a.manifests.forEach((m, i) => {
    const act = td("", "acts");
    if (can("App", "write", a.namespace)) {
      act.append(btn("Edit", "", () => openManifest(a, m.name), busy), btn("Up", "", () => moveManifest(a, i, -1), busy || i === 0),
        btn("Down", "", () => moveManifest(a, i, 1), busy || i === a.manifests.length - 1), btn("Delete", "danger", () => askDelete(a, m), busy));
    }
    body.append(el("tr", "", td(String(i + 1)), td(m.name, "mono"), td(m.type), stateCell(m.state, MANIFEST_STATE, m.message), act));
  });
  finish(body, "No manifest yet.");
  return table;
}

function appRows(a, index) {
  const busy = pending(a), act = td("", "acts"), open = el("button", "open", el("span", "mono", a.name));
  const detail = el("tr", "detail"), cell = tdNode(manifestTable(a, busy)), id = "app-manifests-" + index;
  cell.colSpan = 6; detail.id = id; detail.append(cell);
  open.type = "button"; open.setAttribute("aria-controls", id);
  const draw = () => { detail.hidden = !opened.has(a.name); open.setAttribute("aria-expanded", String(!detail.hidden)); };
  open.onclick = () => { if (!opened.delete(a.name)) opened.add(a.name); draw(); };
  draw();
  if (can("App", "write", a.namespace)) act.append(btn("Deploy", "", () => deployApp(a), busy || !a.manifests.length), btn("Add manifest", "", () => openManifest(a, null), busy));
  if (can("App", "delete", a.namespace)) act.append(btn("Delete", "danger", () => askDelete(a, null), busy));
  // A closed row still tells that one of its manifests failed.
  const count = td(String(a.manifests.length)), bad = a.manifests.filter((m) => m.state === "invalid").length;
  if (bad) count.append(" ", pill(bad + " invalid", "r"));
  return [el("tr", "", tdNode(open), td(a.namespace, "mono"), td(a.pool || "whole cluster"), stateCell(a.state, APP_STATE, a.message), count, act), detail];
}

async function loadApps() {
  const { apps } = await api("GET", "/api/apps"), body = $("apps"), now = JSON.stringify([apps, [...opened]]);
  // Rows that did not change stay in place, so a refresh takes no focus away.
  if (now !== shown) { shown = now; body.replaceChildren(...apps.flatMap(appRows)); finish(body, "No app."); }
  // Applies, deploys and deletes run in the join service. Look again every 3 seconds until none is pending.
  clearTimeout(appTimer);
  if (apps.some(pending)) appTimer = setTimeout(() => { if (!$("main").hidden) loadApps().catch(() => {}); }, 3000);
}

// ---- The editor of one manifest: type, name and YAML

const pods = (app, more) => `  selector:
    matchLabels: {app: ${app}}
${more || ""}  template:
    metadata:
      labels: {app: ${app}}
    spec:
      containers:
        - name: ${app}
          image: nginx:stable
`;
const job = (pad, app) => ["template:", "  spec:", "    restartPolicy: Never", "    containers:", "      - name: " + app,
  "        image: busybox:stable", '        command: ["echo", "done"]'].map((l) => pad + l + "\n").join("");
// type: [label, short name, apiVersion, rest of the YAML]. The appliance puts every object in the app's namespace.
const TYPES = {
  PersistentVolume: ["Persistent volume (PV)", "pv", "v1", (app) => `spec:
  capacity: {storage: 10Gi}
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: manual
  nfs: {server: 192.0.2.10, path: /export/${app}}
`],
  PersistentVolumeClaim: ["Persistent volume claim (PVC)", "pvc", "v1", () => `spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests: {storage: 10Gi}
`],
  ConfigMap: ["Config map", "config", "v1", () => "data:\n  key: value\n"],
  Secret: ["Secret", "secret", "v1", () => "type: Opaque\nstringData:\n  key: value\n"],
  Service: ["Service", "service", "v1", (app) => `spec:
  type: ClusterIP   # LoadBalancer publishes it on a load balancer IP
  selector: {app: ${app}}
  ports:
    - {port: 80, targetPort: 80}
`],
  Ingress: ["Ingress", "ingress", "networking.k8s.io/v1", (app) => `spec:
  rules:
    - host: ${app}.example.com
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service: {name: ${app}, port: {number: 80}}
`],
  Deployment: ["Deployment", "deployment", "apps/v1", (app) => "spec:\n  replicas: 1\n" + pods(app)],
  StatefulSet: ["Stateful set", "statefulset", "apps/v1", (app) => "spec:\n  replicas: 1\n  serviceName: " + app + "\n" + pods(app)],
  DaemonSet: ["Daemon set", "daemonset", "apps/v1", (app) => "spec:\n" + pods(app)],
  Job: ["Job", "job", "batch/v1", (app) => "spec:\n" + job("  ", app)],
  CronJob: ["Cron job", "cronjob", "batch/v1", (app) => 'spec:\n  schedule: "0 3 * * *"\n  jobTemplate:\n    spec:\n' + job("      ", app)],
  Other: ["Other or several kinds", "manifest"],
};

function template(type, app) {
  const [, , version, rest] = TYPES[type] || [];
  if (!version) return "";
  return "apiVersion: " + version + "\nkind: " + type + "\nmetadata:\n  name: " + app + "\n" + rest(app);
}

// appName() is the name for the templates, taken() the manifest names in use. A manifest that exists keeps its name.
function editor(appName, taken, type, manifest) {
  const kind = el("select"), name = el("input"), text = el("textarea");
  for (const [value, [label]] of Object.entries(TYPES)) { const o = el("option", "", label); o.value = value; kind.append(o); }
  name.maxLength = 50; name.required = true; name.autocomplete = "off"; name.title = "lowercase letters, digits and dashes";
  name.pattern = "[a-z0-9]([a-z0-9\\-]{0,48}[a-z0-9])?";
  text.required = true; text.spellcheck = false;
  let filled = null, named = "";     // the template and the name that the editor filled in itself
  const suggest = () => {
    if (manifest || (name.value && name.value !== named)) return;
    const used = taken(name), base = TYPES[kind.value][1]; let n = base;
    for (let i = 2; used.includes(n); i++) n = base + "-" + i;
    name.value = named = n;
  };
  const fit = () => { text.rows = Math.min(30, Math.max(6, text.value.split("\n").length)); };
  const refill = () => { if (!text.value.trim() || text.value === filled) text.value = filled = template(kind.value, appName()); fit(); };
  if (manifest) { kind.value = manifest.type; name.value = manifest.name; name.disabled = true; text.value = manifest.content; }
  else { kind.value = type; suggest(); refill(); }
  fit();
  kind.onchange = () => { suggest(); refill(); };
  // Pasted YAML sets the type, unless it holds an object of the chosen one.
  text.oninput = () => {
    fit();
    const kinds = [...new Set([...text.value.matchAll(/^kind:\s*["']?([A-Za-z]+)/gm)].map((m) => m[1]))];
    if (!kinds.length || kinds.includes(kind.value) || kind.value === "Other" && kinds.length > 1) return;
    kind.value = kinds.length === 1 && TYPES[kinds[0]] ? kinds[0] : "Other"; suggest();
  };
  const node = el("div", "", el("div", "fields", el("label", "", "Type ", kind), el("label", "", "Name ", name)), el("label", "", "YAML", text));
  return { node, name, refill, value: () => ({ name: name.value.trim(), type: kind.value, content: text.value }) };
}

function hideForms() { for (const id of ["app-form", "manifest-form", "delete-form", "ns-form"]) $(id).hidden = true; }

// ---- A new app with its manifests

let drafts = [];
const newName = () => $("app-name").value.trim() || "my-app";

function drawDrafts() {
  drafts.forEach((d, i) => { d.title.textContent = "Manifest " + (i + 1); d.up.disabled = i === 0; });
  $("app-save").textContent = drafts.length ? "Create and deploy" : "Create empty app";
  $("new-manifest").textContent = drafts.length ? "Add another manifest" : "Add manifest";
}

function addDraft(type) {
  const d = editor(newName, (self) => drafts.filter((x) => x.name !== self).map((x) => x.name.value), type);
  d.title = el("strong");
  d.up = btn("Move up", "", () => { const i = drafts.indexOf(d); drafts.splice(i, 1); drafts.splice(i - 1, 0, d); d.box.after(d.box.previousElementSibling); drawDrafts(); });
  d.box = el("div", "draft", el("div", "head", d.title, el("div", "act", d.up, " ", btn("Remove", "", () => { drafts.splice(drafts.indexOf(d), 1); d.box.remove(); drawDrafts(); }))), d.node);
  drafts.push(d); $("new-manifests").append(d.box); drawDrafts();
  return d;
}

$("add-app").onclick = () => {
  hideForms(); const f = $("app-form"), sel = $("app-pool"); f.hidden = false; f.name.value = "";
  sel.replaceChildren(...[["", "whole cluster"], ...poolList.map((p) => [p.name, p.name])].map(([value, text]) => { const o = el("option", "", text); o.value = value; return o; }));
  // Only the namespaces where the user may create apps.
  $("app-namespace").replaceChildren(...namespaceList.filter((n) => !n.deleting && can("App", "write", n.name)).map((n) => { const o = el("option", "", n.name); o.value = n.name; return o; }));
  drafts = []; $("new-manifests").replaceChildren(); addDraft("Deployment"); f.name.focus();
};
$("app-name").oninput = () => { for (const d of drafts) d.refill(); };
$("new-manifest").onclick = () => { addDraft("Deployment").box.scrollIntoView({ block: "nearest" }); };
$("app-cancel").onclick = () => { $("app-form").hidden = true; };
$("app-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, name = f.name.value.trim(), manifests = drafts.map((d) => d.value()), save = $("app-save");
  save.disabled = true;
  try {
    await api("POST", "/api/apps", { name, namespace: f.namespace.value, pool: f.pool.value || null, manifests });
    f.hidden = true; opened.add(name);
    say("App " + name + " created." + (manifests.length ? " Its manifests apply in order now." : ""), "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); $("msg").scrollIntoView({ block: "nearest" }); }
  finally { save.disabled = false; }
};

async function deployApp(a) {
  say("");
  try { await api("POST", url(a.name) + "/deploy"); say("Deploy of " + a.name + " started. The manifests apply in order.", "ok"); await loadApps(); }
  catch (e) { say(e.message, "err"); }
}

async function moveManifest(a, i, step) {
  say(""); const names = a.manifests.map((m) => m.name); [names[i], names[i + step]] = [names[i + step], names[i]];
  try { await api("POST", url(a.name) + "/order", { names }); await loadApps(); }
  catch (e) { say(e.message, "err"); }
}

let editing = null;     // the open editor and its app
async function openManifest(app, name) {
  say(""); let manifest = null;
  try { if (name) manifest = (await api("GET", url(app.name, name))).manifest; } catch (e) { say(e.message, "err"); return; }
  hideForms(); const f = $("manifest-form"); f.hidden = false;
  const edit = editor(() => app.name, () => app.manifests.map((m) => m.name), "Deployment", manifest);
  editing = { app: app.name, edit, taken: name ? [] : app.manifests.map((m) => m.name) };
  $("manifest-title").textContent = name ? "Manifest " + name + " of " + app.name : "New manifest of " + app.name;
  $("manifest-edit").replaceChildren(edit.node);
  f.scrollIntoView({ block: "nearest" });
}
$("manifest-cancel").onclick = () => { $("manifest-form").hidden = true; };
$("manifest-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const { name, type, content } = editing.edit.value();
  // A save replaces the manifest of that name, so a new one must not take it.
  if (editing.taken.includes(name)) { say(editing.app + " has a manifest " + name + " already", "err"); return; }
  try {
    await api("PUT", url(editing.app, name), { type, content });
    ev.target.hidden = true; opened.add(editing.app); say("Manifest " + name + " saved. The dry run and the apply run now.", "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); $("msg").scrollIntoView({ block: "nearest" }); }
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
  try {
    await api("DELETE", url(d.app, d.manifest) + (objects ? "?objects=true" : ""));
    $("delete-form").hidden = true; say(what + (objects ? " is being deleted with its objects" : " deleted"), "ok"); await loadApps();
  } catch (e) { say(e.message, "err"); }
};

// ---- Namespaces. An app runs in one, and several apps can share one. A namespace with apps cannot be deleted.
async function loadNamespaces() {
  if (!can("Namespace", "read")) return;
  namespaceList = (await api("GET", "/api/namespaces")).namespaces;
  const body = $("namespaces"); body.replaceChildren();
  for (const n of namespaceList) {
    const act = td("", "acts");
    if (!n.builtin && can("Namespace", "delete", n.name)) act.append(btn("Delete", "danger", () => deleteNamespace(n), n.deleting || n.apps.length > 0));
    body.append(el("tr", "", td(n.name, "mono"), td(n.apps.join(", ")), td(n.builtin ? "built in" : n.created_by),
      n.deleting ? tdNode(pill("deleting", "a")) : td(""), act));
  }
  finish(body, "No namespace.");
}
$("add-ns").onclick = () => { hideForms(); $("ns-form").reset(); $("ns-form").hidden = false; $("ns-form").name.focus(); };
$("ns-cancel").onclick = () => { $("ns-form").hidden = true; };
$("ns-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  try {
    await api("POST", "/api/namespaces", { name: ev.target.name.value.trim() });
    ev.target.hidden = true; say("Namespace " + ev.target.name.value.trim() + " added. It is created in the cluster with the first manifest of an app in it.", "ok");
    await loadNamespaces();
  } catch (e) { say(e.message, "err"); }
};
async function deleteNamespace(n) {
  say("");
  if (!confirm("Delete namespace " + n.name + "?\nEverything left in it in the cluster is deleted too.")) return;
  try { await api("DELETE", "/api/namespaces/" + encodeURIComponent(n.name)); say("Namespace " + n.name + " is being deleted", "ok"); await loadNamespaces(); }
  catch (e) { say(e.message, "err"); }
}

async function load() {
  poolList = can("Pool", "read") ? (await api("GET", "/api/pools")).pools : [];
  await Promise.all([loadNamespaces(), can("App", "read") && loadApps()]);
}

start(load);
