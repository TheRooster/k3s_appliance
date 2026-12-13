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

function show(signedIn, user) {
  $("login").hidden = signedIn; $("main").hidden = !signedIn; $("bar").hidden = !signedIn;
  if (signedIn) $("who").textContent = user || "";
}

function td(text, cls) { const c = document.createElement("td"); c.textContent = text == null ? "" : text; if (cls) c.className = cls; return c; }
function tdNode(node, cls) { const c = document.createElement("td"); c.append(node); if (cls) c.className = cls; return c; }
function pill(text, cls) { const s = document.createElement("span"); s.className = "pill " + cls; s.textContent = text; return s; }
function btn(text, cls, fn, disabled) {
  const b = document.createElement("button"); b.type = "button"; b.textContent = text; if (cls) b.className = cls;
  b.disabled = !!disabled; b.onclick = fn; return b;
}
function lamp(name, note, colour) {
  const d = document.createElement("div"); d.className = "lamp"; d.style.setProperty("--c", "var(--" + colour + ")");
  const i = document.createElement("i"), s = document.createElement("small");
  s.textContent = note; d.append(i, name, s); return d;
}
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

function hardware(f) {
  const parts = [];
  if (f.cpu_cores) parts.push(f.cpu_cores + " cores" + (f.cpu_mhz ? " " + (f.cpu_mhz / 1000).toFixed(1) + " GHz" : ""));
  if (f.memory_bytes) parts.push((f.memory_bytes / 2 ** 30).toFixed(1) + " GiB");
  if (f.arch) parts.push(f.arch);
  if (f.model) parts.push(f.model);
  (f.gpus || []).forEach((g) => parts.push((g.discrete ? "GPU " : "display ") + [g.make, g.model].filter(Boolean).join(" ") || g.vendor_id + ":" + g.device_id));
  (f.disks || []).forEach((d) => parts.push("disk " + d.name + (d.size_bytes ? " " + (d.size_bytes / 2 ** 30).toFixed(0) + " GiB" : "") +
    (d.rotational === false ? " SSD" : d.rotational === true ? " HDD" : "")));
  if ((f.other_macs || []).length) parts.push("other MACs: " + f.other_macs.join(", "));
  return parts.join(", ");
}

function clusterState(n) {
  if (n.k8s_ready === true) return ["Ready", "g"];
  if (n.k8s_ready === false) return ["NotReady", "a"];
  return ["Not joined", "m"];
}

function nodeStatus(n) {
  if (n.status === "active") return ["Active", "g"];
  if (n.status === "lost") return ["Lost", "r"];
  if (n.status === "pre_config") return n.pre_config ? ["Pre-config set", "b"] : ["Waiting for pre-config", "a"];
  return [n.status || "unknown", "m"];
}

// Lamp colour for the map: lost and not ready first, then joined, then waiting.
function lampColour(n) {
  if (n.status === "lost") return "red";
  if (n.k8s_ready === false) return "amber";
  if (n.k8s_ready === true) return "green";
  return n.pre_config ? "blue" : "amber";
}

// The name an operator knows a worker by. A node that is not configured yet has no hostname, only a MAC.
function nodeName(n) { return n.hostname || n.current_mac; }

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
