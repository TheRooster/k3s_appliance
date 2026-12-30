"use strict";
// Appliance settings that belong to no node: the admin UI certificate, the SSH keys that waiting workers accept, the
// users, the roles and the activity list. Each panel loads only when the user may read it.

let tlsNow = null;
const SOURCES = { "self-signed": "Self-signed by the installer", upload: "Uploaded", acme: "ACME" };

async function loadTls() {
  if (!can("Certificate", "read")) return;
  const t = tlsNow = await api("GET", "/api/tls"), a = t.acme;
  const rows = [["Source", SOURCES[t.source] || t.source]];
  if (t.source !== "self-signed") rows.push(["Names", t.domains.join(", ") || t.subject], ["Issuer", t.issuer], ["Ends", t.not_after && new Date(t.not_after).toLocaleString()]);
  if (t.source === "acme") {
    rows.push(["DNS provider", a.provider], ["Directory", a.server],
      ["Last run", a.pending ? "a certificate is asked for, the next run is within 5 minutes" : a.last_run ? new Date(a.last_run).toLocaleString() + " (" + ago(a.last_run) + ")" : "not yet"]);
    if (a.last_result) rows.push(["Result", (a.last_ok ? "" : "failed: ") + a.last_result, a.last_ok ? "pre" : "pre err"]);
  }
  rows.push(["Changed", t.updated_by ? new Date(t.updated_at).toLocaleString() + " by " + t.updated_by : "never"]);
  $("cert-info").replaceChildren(...rows.flatMap(([k, v, cls]) => [el("dt", "", k), el("dd", cls || "", v == null || v === "" ? "–" : String(v))]));
  $("cert-renew").hidden = t.source !== "acme";
  $("cert-self").hidden = t.source === "self-signed";
}

const lines = (text) => text.split("\n").map((l) => l.trim()).filter(Boolean);
const list = (text) => text.split(",").map((s) => s.trim()).filter(Boolean);
function closeCertForms() { $("cert-upload-form").hidden = $("cert-acme-form").hidden = true; }
$("cert-upload").onclick = () => { closeCertForms(); $("cert-upload-form").reset(); $("cert-upload-form").hidden = false; };
$("cert-upload-cancel").onclick = closeCertForms;
$("cert-upload-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  try {
    await api("PUT", "/api/tls/upload", { certificate: ev.target.certificate.value, key: ev.target.key.value });
    closeCertForms(); say("Certificate saved. Every admin node serves it within 30 seconds.", "ok"); await Promise.all([loadTls(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};
$("cert-acme").onclick = () => {
  closeCertForms(); const f = $("cert-acme-form"), a = (tlsNow || {}).acme || {}; f.reset();
  f.domains.value = (a.domains || []).join(", "); f.email.value = a.email || ""; f.server.value = a.server || "";
  f.provider.value = a.provider || ""; f.resolvers.value = (a.resolvers || []).join(", "); f.propagation_wait.value = a.propagation_wait || 0;
  $("cert-env-note").textContent = (a.env_names || []).length ? "Stored: " + a.env_names.join(", ") + ". Leave the credentials empty to keep them." : "No credentials stored.";
  f.hidden = false; f.domains.focus();
};
$("cert-acme-cancel").onclick = closeCertForms;
$("cert-acme-form").onsubmit = async (ev) => {
  ev.preventDefault(); say(""); const f = ev.target;
  const body = { domains: list(f.domains.value.toLowerCase()), email: f.email.value.trim(), server: f.server.value.trim(), provider: f.provider.value.trim(),
    resolvers: list(f.resolvers.value), propagation_wait: Number(f.propagation_wait.value) || 0 };
  if (f.ca_pem.value.trim()) body.ca_pem = f.ca_pem.value;
  if (f.env.value.trim()) {
    body.env = {};
    for (const l of lines(f.env.value)) { const i = l.indexOf("="); if (i < 1) { say("Each credential line is NAME=value", "err"); return; } body.env[l.slice(0, i).trim()] = l.slice(i + 1); }
  }
  try {
    await api("PUT", "/api/tls/acme", body);
    closeCertForms(); say("Saved. The next renewal run, within 5 minutes, asks for a certificate.", "ok"); await Promise.all([loadTls(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};
$("cert-renew").onclick = async () => {
  say("");
  try { await api("POST", "/api/tls/renew"); say("A new certificate is asked for. The next run is within 5 minutes.", "ok"); await Promise.all([loadTls(), loadAudit(true)]); }
  catch (e) { say(e.message, "err"); }
};
$("cert-self").onclick = async () => {
  say("");
  if (!confirm("Serve the self-signed certificate again?\nBrowsers then warn about the admin UI. The stored certificate and ACME settings stay.")) return;
  try { await api("PUT", "/api/tls/self-signed"); say("Every admin node serves the self-signed certificate within 30 seconds.", "ok"); await Promise.all([loadTls(), loadAudit(true)]); }
  catch (e) { say(e.message, "err"); }
};

async function loadKeys() {
  const { keys } = await api("GET", "/api/ssh-keys");
  const body = $("ssh-keys"); body.replaceChildren();
  for (const k of keys) {
    const tr = document.createElement("tr");
    tr.append(td(k.label), td(k.type), td(k.fingerprint, "mono fp"), td(k.created_by), when(k.created_at));
    const act = td("", "acts"); act.append(btn("Delete", "danger need-SSHKey-delete", () => deleteKey(k))); tr.append(act); body.append(tr);
  }
  finish(body, "No key stored. Workers that wait for pre-config run no SSH server.");
}

async function deleteKey(k) {
  say("");
  if (!confirm("Delete key " + k.label + "?\nWaiting workers stop accepting it within 30 seconds. Open sessions stay open.")) return;
  try { await api("DELETE", "/api/ssh-keys/" + encodeURIComponent(k.label)); say("Key " + k.label + " deleted", "ok"); await Promise.all([loadKeys(), loadAudit(true)]); }
  catch (e) { say(e.message, "err"); }
}

$("add-key").onclick = () => { $("key-form").reset(); $("key-form").hidden = false; $("key-label").focus(); };
$("key-cancel").onclick = () => { $("key-form").hidden = true; };
$("key-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  try {
    await api("POST", "/api/ssh-keys", { label: ev.target.label.value.trim(), key: ev.target.key.value });
    ev.target.hidden = true; say("Key saved. Waiting workers pick it up within 30 seconds.", "ok"); await Promise.all([loadKeys(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};

async function loadUsers() {
  if (!can("User", "read")) return;
  const { users } = await api("GET", "/api/users");
  const body = $("users"); body.replaceChildren();
  for (const u of users) {
    const tr = document.createElement("tr");
    tr.append(td(u.me ? u.username + " (you)" : u.username), td(u.roles.join(", ")), when(u.created_at));
    const act = td("", "acts");
    act.append(btn("Roles", "need-User-write", () => editRoles(u)));
    if (!u.me) act.append(" ", btn("Delete", "danger need-User-delete", () => deleteUser(u)));
    tr.append(act); body.append(tr);
  }
  finish(body, "No user.");
}

async function deleteUser(u) {
  say("");
  if (!confirm("Delete user " + u.username + "?\nThey are signed out at their next request.")) return;
  try { await api("DELETE", "/api/users/" + encodeURIComponent(u.username)); say("User " + u.username + " deleted", "ok"); await Promise.all([loadUsers(), loadAudit(true)]); }
  catch (e) { say(e.message, "err"); }
}

// The role boxes of the user forms come from the roles of the appliance.
let ROLES = [];
function drawRoleBoxes() {
  for (const box of document.querySelectorAll(".role-boxes")) {
    box.replaceChildren(el("legend", "", "Roles"));
    for (const r of ROLES) {
      const c = document.createElement("input"); c.type = "checkbox"; c.name = "roles"; c.value = r.name;
      box.append(el("label", "", c, " " + r.name + (r.description ? ": " + r.description : "")));
    }
  }
}
function formRoles(form) { return [...form.querySelectorAll("input[name=roles]:checked")].map((c) => c.value); }
function setRoles(form, roles) { for (const c of form.querySelectorAll("input[name=roles]")) c.checked = roles.includes(c.value); }

async function loadRoles() {
  if (!can("Role", "read")) return;
  ({ roles: ROLES } = await api("GET", "/api/roles"));
  drawRoleBoxes();
  const body = $("roles"); body.replaceChildren();
  for (const r of ROLES) {
    const tr = document.createElement("tr");
    tr.append(td(r.name, "mono"), td(r.description), td(String(r.users)));
    const act = td("", "acts");
    if (!r.builtin) act.append(btn("Edit", "need-Role-write", () => openRole(r)), " ", btn("Delete", "danger need-Role-delete", () => deleteRole(r)));
    tr.append(act); body.append(tr);
  }
  finish(body, "No role.");
}

// The grid of the role form: a row per object, a box per action it has, and the scope as names split by commas.
// A role whose scopes differ between the actions of one object is saved with the scopes of the row.
let CATALOGUE = [], editingRole = null;
function drawGrid(grants) {
  const body = $("grant-rows"); body.replaceChildren();
  for (const o of CATALOGUE) {
    const mine = grants.filter((g) => g.object === o.object);
    const tr = el("tr", ""); tr.dataset.object = o.object;
    tr.append(td(o.object, "mono"));
    tr.firstChild.title = o.about;
    for (const a of ["read", "write", "delete"]) {
      if (!o.actions.includes(a)) { tr.append(td("")); continue; }
      const c = document.createElement("input"); c.type = "checkbox"; c.value = a; c.setAttribute("aria-label", a + " " + o.object);
      c.checked = mine.some((g) => g.action === a); tr.append(tdNode(c));
    }
    if (o.scope) {
      const s = document.createElement("input"); s.name = "scope"; s.placeholder = "all " + o.scope + "s"; s.setAttribute("aria-label", "scope of " + o.object);
      s.value = [...new Set(mine.map((g) => g.scope).filter((x) => x !== "*"))].join(", ");
      tr.append(tdNode(s));
    } else tr.append(td(""));
    body.append(tr);
  }
}
function gridGrants() {
  const out = [];
  for (const tr of $("grant-rows").children) {
    const s = tr.querySelector("input[name=scope]");
    const scopes = s && s.value.trim() ? s.value.split(",").map((x) => x.trim()).filter(Boolean) : ["*"];
    for (const c of tr.querySelectorAll("input[type=checkbox]:checked")) for (const scope of scopes) out.push({ object: tr.dataset.object, action: c.value, scope });
  }
  return out;
}
async function openRole(r) {
  say("");
  if (!CATALOGUE.length) ({ objects: CATALOGUE } = await api("GET", "/api/permissions"));
  editingRole = r; const f = $("role-form"); f.reset();
  $("role-title").textContent = r ? "Role " + r.name : "Add a role";
  $("role-name-label").hidden = !!r; f.name.required = !r;
  if (r) f.description.value = r.description;
  drawGrid(r ? r.grants : []); f.hidden = false;
}
$("add-role").onclick = () => openRole(null).catch((e) => say(e.message, "err"));
$("role-cancel").onclick = () => { $("role-form").hidden = true; };
$("role-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, body = { description: f.description.value.trim(), grants: gridGrants() };
  try {
    if (editingRole) await api("PUT", "/api/roles/" + encodeURIComponent(editingRole.name), body);
    else await api("POST", "/api/roles", Object.assign({ name: f.name.value.trim() }, body));
    f.hidden = true; say("Role saved", "ok"); await Promise.all([loadRoles(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};
async function deleteRole(r) {
  say("");
  if (!confirm("Delete role " + r.name + "?\nIts " + r.users + " users lose its permissions at their next request.")) return;
  try { await api("DELETE", "/api/roles/" + encodeURIComponent(r.name)); say("Role " + r.name + " deleted", "ok"); await Promise.all([loadRoles(), loadUsers(), loadAudit(true)]); }
  catch (e) { say(e.message, "err"); }
}

let rolesOf = null;
function editRoles(u) {
  for (const id of ["user-form", "pw-form"]) $(id).hidden = true;
  rolesOf = u.username; $("roles-title").textContent = "Roles of " + u.username;
  setRoles($("roles-form"), u.roles); $("roles-form").hidden = false;
}
$("roles-cancel").onclick = () => { $("roles-form").hidden = true; };
$("roles-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  try {
    await api("PUT", "/api/users/" + encodeURIComponent(rolesOf) + "/roles", { roles: formRoles(ev.target) });
    ev.target.hidden = true; say("Roles of " + rolesOf + " saved", "ok"); await Promise.all([loadUsers(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};

// Both forms ask for the new password twice, so a typo does not lock the user out.
function samePasswords(form, field) {
  if (form[field].value === form.again.value) return true;
  say("The two passwords differ", "err"); form.again.focus(); return false;
}
$("add-user").onclick = () => { $("pw-form").hidden = $("roles-form").hidden = true; $("user-form").reset(); $("user-form").hidden = false; $("user-form").username.focus(); };
$("user-cancel").onclick = () => { $("user-form").hidden = true; };
$("user-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target;
  if (!samePasswords(f, "password")) return;
  try {
    await api("POST", "/api/users", { username: f.username.value.trim(), password: f.password.value, roles: formRoles(f) });
    f.hidden = true; say("User " + f.username.value.trim() + " added", "ok"); f.reset(); await Promise.all([loadUsers(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};
$("change-pw").onclick = () => { $("user-form").hidden = $("roles-form").hidden = true; $("pw-form").reset(); $("pw-form").hidden = false; $("pw-form").current.focus(); };
$("pw-cancel").onclick = () => { $("pw-form").hidden = true; };
$("pw-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target;
  if (!samePasswords(f, "new")) return;
  try {
    await api("POST", "/api/password", { current: f.current.value, new: f.new.value });
    f.hidden = true; f.reset(); say("Password changed. Your other sessions are signed out.", "ok"); await loadAudit(true);
  } catch (e) { say(e.message, "err"); }
};

// The activity list: 100 rows a page. "Show older" adds the next page, and the filter starts again from the newest.
let auditLast = null;
function detailText(d) {
  return Object.entries(d || {}).filter(([k]) => k !== "status")
    .map(([k, v]) => k + "=" + (typeof v === "string" ? v : JSON.stringify(v))).join(" ");
}
async function loadAudit(reset) {
  if (!can("Audit", "read")) return;
  const q = $("audit-q").value.trim(), body = $("audit");
  if (reset) auditLast = null;
  const qs = new URLSearchParams({ limit: "100" });
  if (q) qs.set("q", q);
  if (auditLast != null) qs.set("before", auditLast);
  const { entries, more } = await api("GET", "/api/audit?" + qs);
  if (reset) body.replaceChildren();
  for (const e of entries) {
    const tr = document.createElement("tr");
    tr.append(when(e.at), td(e.user), td(e.action), td(e.object, "mono"), td(detailText(e.detail), "mono"));
    body.append(tr);
  }
  if (entries.length) auditLast = entries[entries.length - 1].id;
  $("audit-more").hidden = !more;
  finish(body, q ? "No change matches the filter." : "No change recorded yet.");
}
let auditTimer = null;
$("audit-q").oninput = () => { clearTimeout(auditTimer); auditTimer = setTimeout(() => loadAudit(true).catch((e) => say(e.message, "err")), 300); };
$("audit-more").onclick = () => loadAudit(false).catch((e) => say(e.message, "err"));

start(() => Promise.all([loadTls(), can("SSHKey", "read") && loadKeys(), loadUsers(), loadRoles(), loadAudit(true)]));
