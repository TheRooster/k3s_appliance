"use strict";
// Appliance settings that belong to no node: the SSH keys that waiting workers accept, the users, and the activity
// list.

async function loadKeys() {
  const { keys } = await api("GET", "/api/ssh-keys");
  const body = $("ssh-keys"); body.replaceChildren();
  for (const k of keys) {
    const tr = document.createElement("tr");
    tr.append(td(k.label), td(k.type), td(k.fingerprint, "mono fp"), td(k.created_by), when(k.created_at));
    const act = td("", "acts"); act.append(btn("Delete", "danger", () => deleteKey(k))); tr.append(act); body.append(tr);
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
  const { users } = await api("GET", "/api/users");
  const body = $("users"); body.replaceChildren();
  for (const u of users) {
    const tr = document.createElement("tr");
    tr.append(td(u.me ? u.username + " (you)" : u.username), when(u.created_at));
    const act = td("", "acts");
    if (!u.me) act.append(btn("Delete", "danger", () => deleteUser(u)));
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

// Both forms ask for the new password twice, so a typo does not lock the user out.
function samePasswords(form, field) {
  if (form[field].value === form.again.value) return true;
  say("The two passwords differ", "err"); form.again.focus(); return false;
}
$("add-user").onclick = () => { $("pw-form").hidden = true; $("user-form").reset(); $("user-form").hidden = false; $("user-form").username.focus(); };
$("user-cancel").onclick = () => { $("user-form").hidden = true; };
$("user-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target;
  if (!samePasswords(f, "password")) return;
  try {
    await api("POST", "/api/users", { username: f.username.value.trim(), password: f.password.value });
    f.hidden = true; say("User " + f.username.value.trim() + " added", "ok"); f.reset(); await Promise.all([loadUsers(), loadAudit(true)]);
  } catch (e) { say(e.message, "err"); }
};
$("change-pw").onclick = () => { $("user-form").hidden = true; $("pw-form").reset(); $("pw-form").hidden = false; $("pw-form").current.focus(); };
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

start(() => Promise.all([loadKeys(), loadUsers(), loadAudit(true)]));
