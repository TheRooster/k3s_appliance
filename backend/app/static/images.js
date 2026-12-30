"use strict";
// Worker images (worker images plan, step 8): the versions, their copies on the admin nodes, upload and delete.
const CHUNK = 8 * 1024 * 1024;   // the largest body the chunk route takes
const ARCH_NAMES = ["x86_64", "aarch64"];
let busy = false, chosen = null, data = null;

const bytes = (n) => n >= 2 ** 30 ? (n / 2 ** 30).toFixed(1) + " GiB" : n >= 2 ** 20 ? Math.round(n / 2 ** 20) + " MiB" : Math.round(n / 1024) + " KiB";
const label = (i) => i.name + " version " + i.version;

// One line per architecture: its roles and their total size. The file names are in the tooltip.
function filesCell(i) {
  const arches = Object.entries(i.arches), c = td(arches.map(([arch, a]) => arch + ": " + Object.keys(a.files).join(", ") +
    " (" + bytes(Object.values(a.files).reduce((s, f) => s + f.size, 0)) + ")").join("\n"), "pre files");
  c.title = arches.map(([arch, a]) => arch + "\n" + Object.entries(a.files).map(([role, f]) =>
    "  " + role + ": " + f.name + ", " + bytes(f.size) + ", sha256 " + f.sha256).join("\n")).join("\n");
  return c;
}

function argsText(i) {
  const per = Object.entries(i.arches).filter(([, a]) => a.kernel_args).map(([arch, a]) => arch + ": " + a.kernel_args);
  return [i.kernel_args, ...per].filter(Boolean).join("\n");
}

function stateCell(i) {
  if (i.state === "ready") return tdNode(pill("ready", "g"));
  const sent = Object.values(i.arches).reduce((s, a) => s + Object.values(a.files).reduce((t, f) => t + f.uploaded, 0), 0);
  const c = tdNode(pill("uploading", "a"));
  c.append(el("small", "", bytes(sent) + " of " + bytes(i.bytes)));
  return c;
}

function copiesCell(i, hosts) {
  if (i.state !== "ready") return td("");
  const lacking = hosts.filter((h) => !i.copies.includes(h));
  const c = tdNode(pill(i.copies.length + " of " + Math.max(hosts.length, i.copies.length), lacking.length ? "a" : "g"));
  if (lacking.length) c.append(el("small", "", "copying to " + lacking.join(", ")));
  return c;
}

// One tab per image name. The table shows the chosen name, newest version first.
function drawTabs() {
  const names = [...new Set(data.images.map((i) => i.name))].sort(), bar = $("image-tabs");
  if (!names.includes(chosen)) chosen = names[0] || null;
  const focused = bar.contains(document.activeElement);
  bar.replaceChildren(...names.map((name) => {
    const t = el("button", "", name);
    t.type = "button"; t.setAttribute("role", "tab"); t.setAttribute("aria-selected", String(name === chosen));
    t.setAttribute("aria-controls", "versions"); t.tabIndex = name === chosen ? 0 : -1;
    t.onclick = () => choose(name); return t;
  }));
  bar.onkeydown = (ev) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[ev.key];
    if (!step || !names.length) return;
    ev.preventDefault(); choose(names[(names.indexOf(chosen) + step + names.length) % names.length]);
  };
  if (focused && chosen) bar.querySelector("[aria-selected=true]").focus();
  drawVersions();
}

function choose(name) { chosen = name; drawTabs(); $("image-tabs").querySelector("[aria-selected=true]").focus(); }

async function load() {
  data = await api("GET", "/api/images");
  drawTabs();
}

function drawVersions() {
  const { hosts, discovery_id } = data, images = data.images.filter((i) => i.name === chosen).sort((a, b) => b.version - a.version);
  const body = $("images"); body.replaceChildren();
  for (const i of images) {
    const tr = document.createElement("tr"), name = td("version " + i.version, "ver");
    if (i.id === discovery_id) name.append(el("small", "", "discovery boots this version"));
    const created = when(i.created_at); created.append(el("small", "", "by " + i.created_by));
    tr.append(name, stateCell(i), filesCell(i), td(argsText(i), "pre mono args"), copiesCell(i, hosts),
              td(i.pools.join(", ")), td(i.nodes), created);
    const act = td("", "acts");
    // The API refuses these too. The button says so before the operator asks.
    const why = i.pools.length ? "pools " + i.pools.join(", ") + " use it" : i.id === discovery_id ? "discovery boots it" : "";
    const del = btn("Delete", "danger need-Image-delete", () => deleteImage(i), !!why);
    if (why) del.title = "Cannot delete: " + why;
    act.append(del); tr.append(act); body.append(tr);
  }
  finish(body, "No image.");
}

async function deleteImage(i) {
  say("");
  if (!confirm("Delete " + label(i) + " and its files on every admin node?")) return;
  try { await api("DELETE", "/api/images/" + i.id); say(label(i) + " deleted", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

// One block per architecture: the arch, the kernel, the initrd, more files with a role each, and its own arguments.
function fileRow(role, fixed) {
  const row = el("div", "mount file");
  const r = el("input"); r.name = "role"; r.value = role || ""; r.placeholder = "role, for example root"; r.required = true;
  r.pattern = "[a-z][a-z0-9_]{0,31}"; r.size = 14; r.readOnly = !!fixed;
  const f = el("input"); f.type = "file"; f.name = "file"; f.required = true;
  row.append(r, f);
  if (!fixed) row.append(btn("Remove", "", () => row.remove()));
  return row;
}

function archBlock() {
  const box = el("fieldset", "arch"), legend = el("legend", "", "Architecture");
  const sel = el("select"); sel.name = "arch";
  for (const a of ARCH_NAMES) { const o = el("option", "", a); o.value = a; sel.append(o); }
  sel.value = ARCH_NAMES[$("arches").children.length % ARCH_NAMES.length];
  const files = el("div", "files", fileRow("kernel", true), fileRow("initrd", true), fileRow("root"));
  const args = el("input"); args.name = "arch_args"; args.size = 50; args.placeholder = "console=ttyAMA0";
  box.append(legend, el("label", "", "Architecture ", sel), files, btn("Add file", "", () => files.append(fileRow(""))),
             el("label", "", "Kernel arguments for this architecture only ", args));
  if ($("arches").children.length) box.append(btn("Remove architecture", "", () => box.remove()));
  return box;
}

async function sha256(file) {
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function progress(text) { $("upload-progress").textContent = text; }

// A chunk the server has already answers 409 with its offset, so a retry goes on from there.
async function sendFile(id, arch, role, file) {
  let offset = 0;
  while (offset < file.size) {
    const r = await fetch("/api/images/" + id + "/files/" + arch + "/" + role + "?offset=" + offset, {
      method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/octet-stream" },
      body: file.slice(offset, offset + CHUNK) });
    let data = {};
    try { data = await r.json(); } catch (e) { /* empty body */ }
    if (r.status === 409 && typeof data.offset === "number") { offset = data.offset; continue; }
    if (!r.ok) throw new Error(arch + " " + role + ": " + (data.error || "HTTP " + r.status));
    offset = data.offset;
    progress("Sending " + arch + " " + file.name + ": " + bytes(offset) + " of " + bytes(file.size));
  }
}

$("image-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  if (busy) return;
  const f = ev.target, arches = {}, sends = [];
  for (const box of $("arches").querySelectorAll("fieldset.arch")) {
    const arch = box.querySelector("[name=arch]").value;
    if (arches[arch]) { say("Each architecture may appear once", "err"); return; }
    const entry = { files: {} }, extra = box.querySelector("[name=arch_args]").value.trim();
    if (extra) entry.kernel_args = extra;
    for (const row of box.querySelectorAll("div.file")) {
      const role = row.querySelector("[name=role]").value.trim(), file = row.querySelector("[name=file]").files[0];
      if (entry.files[role]) { say(arch + " has the role " + role + " twice", "err"); return; }
      entry.files[role] = { file };
      sends.push([arch, role, file]);
    }
    arches[arch] = entry;
  }
  busy = true; $("upload-start").disabled = true;
  try {
    for (const [arch, role, file] of sends) {
      progress("Computing the sha256 of " + arch + " " + file.name);
      arches[arch].files[role] = { name: file.name, size: file.size, sha256: await sha256(file) };
    }
    const image = await api("POST", "/api/images", { name: imageName(), kernel_args: f.kernel_args.value.trim(), arches });
    chosen = image.name;   // the list opens on this name, also when the upload fails below
    for (const [arch, role, file] of sends) await sendFile(image.id, arch, role, file);
    progress("Checking the files on the admin node");
    await api("POST", "/api/images/" + image.id + "/finish");
    progress(""); f.hidden = true;
    say(label(image) + " is ready. The other admin nodes copy it within a minute.", "ok");
  } catch (e) {
    progress(""); say(e.message + ". The upload stays in the list. Delete it to start again.", "err");
  } finally {
    busy = false; $("upload-start").disabled = false; await load();
  }
};

// The name comes from the list of existing images, so a typo cannot start a new image by mistake. The last entry
// asks for a new name.
const imageName = () => $("image-name").value || $("image-form").name.value.trim();
function showNewName() {
  const isNew = !$("image-name").value, input = $("image-form").name;
  $("new-name").hidden = !isNew; input.disabled = !isNew;   // a disabled field is not checked on submit
}
$("image-name").onchange = showNewName;

$("add-image").onclick = () => {
  const f = $("image-form"); f.reset(); f.hidden = false; progress("");
  const names = [...new Set(data.images.map((i) => i.name))].sort(), sel = $("image-name");
  sel.replaceChildren(...names.map((n) => { const o = el("option", "", n); o.value = n; return o; }), el("option", "", "New image\u2026"));
  sel.lastChild.value = "";
  // The open tab is the likely target. With no image yet, only a new name makes sense.
  sel.value = names.includes(chosen) ? chosen : "";
  showNewName();
  $("arches").replaceChildren(); $("arches").append(archBlock());
  f.scrollIntoView({ block: "nearest" });
};
$("add-arch").onclick = () => $("arches").append(archBlock());
$("image-cancel").onclick = () => { if (!busy) $("image-form").hidden = true; };

start(load, 15);
