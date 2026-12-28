"use strict";
// Appliance settings that belong to no node. For now: the SSH keys that waiting workers accept.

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
  try { await api("DELETE", "/api/ssh-keys/" + encodeURIComponent(k.label)); say("Key " + k.label + " deleted", "ok"); await loadKeys(); }
  catch (e) { say(e.message, "err"); }
}

$("add-key").onclick = () => { $("key-form").reset(); $("key-form").hidden = false; $("key-label").focus(); };
$("key-cancel").onclick = () => { $("key-form").hidden = true; };
$("key-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  try {
    await api("POST", "/api/ssh-keys", { label: ev.target.label.value.trim(), key: ev.target.key.value });
    ev.target.hidden = true; say("Key saved. Waiting workers pick it up within 30 seconds.", "ok"); await loadKeys();
  } catch (e) { say(e.message, "err"); }
};

start(loadKeys);
