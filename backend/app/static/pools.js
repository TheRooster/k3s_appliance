"use strict";
let poolList = [];

function describePool(rules, mounts) {
  const r = [];
  if (rules.arch) r.push(rules.arch);
  if (rules.min_cpu_cores) r.push(rules.min_cpu_cores + "+ cores");
  if (rules.min_memory_gib) r.push(rules.min_memory_gib + "+ GiB");
  if (rules.min_disks) r.push(rules.min_disks + "+ disks");
  if (rules.mac_prefix) r.push("MAC " + rules.mac_prefix + "*");
  if (rules.vendor_contains) r.push("vendor " + rules.vendor_contains);
  if (rules.model_contains) r.push("model " + rules.model_contains);
  if (rules.discrete_gpu !== undefined) r.push(rules.discrete_gpu ? "discrete GPU" : "no discrete GPU");
  if (rules.gpu_contains) r.push("GPU " + rules.gpu_contains);
  const m = mounts.map((x) => x.mountpoint + (x.ssd === true ? " (SSD)" : x.ssd === false ? " (HDD)" : "") +
    (x.min_size_gib ? " " + x.min_size_gib + "+ GiB" : ""));
  return [r.join(", ") || "never matches by itself", m.join(", ")];
}

async function load() {
  poolList = (await api("GET", "/api/pools")).pools;
  const body = $("pools"); body.replaceChildren();
  for (const p of poolList) {
    const tr = document.createElement("tr"), [rules, mounts] = describePool(p.rules, p.mounts);
    tr.append(td(p.name), td(imageName(p)), td(Object.entries(p.labels).map(([k, v]) => k + "=" + v).join(", "), "mono"),
              td(rules), td(mounts), td(p.nodes));
    const act = td("", "acts");
    act.append(btn("Edit", "", () => openPool(p)), btn("Delete", "danger", () => deletePool(p), p.name === "kube" || p.nodes > 0));
    tr.append(act); body.append(tr);
  }
  finish(body, "No pool.");
}

function poolMountRow(m) {
  const row = document.createElement("div"); row.className = "mount";
  const num = (name, v, ph) => { const i = document.createElement("input"); i.name = name; i.type = "number"; i.min = "0.1"; i.step = "any"; i.placeholder = ph; i.value = v == null ? "" : v; i.size = 8; return i; };
  const point = document.createElement("input"); point.name = "mountpoint"; point.value = m.mountpoint || ""; point.placeholder = "/var/lib/data"; point.required = true;
  const fs = document.createElement("select"); fs.name = "fstype";
  for (const f of ["ext4", "xfs"]) { const o = document.createElement("option"); o.value = o.textContent = f; fs.append(o); }
  fs.value = m.fstype || "ext4";
  const ssd = document.createElement("select"); ssd.name = "ssd";
  for (const [v, t] of [["", "SSD or HDD"], ["true", "SSD only"], ["false", "HDD only"]]) { const o = document.createElement("option"); o.value = v; o.textContent = t; ssd.append(o); }
  ssd.value = m.ssd === true ? "true" : m.ssd === false ? "false" : "";
  row.append(point, fs, num("min_size_gib", m.min_size_gib, "min GiB"), num("max_size_gib", m.max_size_gib, "max GiB"), ssd,
             btn("Remove", "", () => row.remove()));
  return row;
}

function imageName(p) { return p.image ? p.image.name + " version " + p.image.version : "none"; }

let editingPool = null;
function openPool(p) {
  editingPool = p; const f = $("pool-form"); f.hidden = false;
  $("pool-title").textContent = p ? "Pool " + p.name : "New pool";
  f.name.value = p ? p.name : ""; f.name.disabled = !!p;
  $("pool-image").textContent = p ? imageName(p) : "the image of pool kube";
  $("pool-labels").value = p ? Object.entries(p.labels).map(([k, v]) => k + "=" + v).join("\n") : "";
  const rules = p ? p.rules : {};
  for (const k of ["arch", "min_cpu_cores", "min_memory_gib", "min_disks", "mac_prefix", "vendor_contains", "model_contains", "gpu_contains"]) f[k].value = rules[k] == null ? "" : rules[k];
  f.discrete_gpu.value = rules.discrete_gpu === undefined ? "" : String(rules.discrete_gpu);
  const box = $("pool-mounts"); box.replaceChildren();
  (p ? p.mounts : []).forEach((m) => box.append(poolMountRow(m)));
  const add = btn("Add mount", "", () => box.insertBefore(poolMountRow({}), add)); box.append(add);
  f.scrollIntoView({ block: "nearest" });
}
$("add-pool").onclick = () => openPool(null);
$("pool-cancel").onclick = () => { $("pool-form").hidden = true; };

$("pool-form").onsubmit = async (ev) => {
  ev.preventDefault(); say("");
  const f = ev.target, labels = {};
  for (const line of f.labels.value.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const i = line.indexOf("=");
    if (i < 1) { say("A label line must be key=value: " + line, "err"); return; }
    labels[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  }
  const rules = {};
  for (const k of ["arch", "mac_prefix", "vendor_contains", "model_contains", "gpu_contains"]) if (f[k].value.trim()) rules[k] = f[k].value.trim();
  if (f.discrete_gpu.value) rules.discrete_gpu = f.discrete_gpu.value === "true";
  for (const k of ["min_cpu_cores", "min_memory_gib", "min_disks"]) if (f[k].value !== "") rules[k] = Number(f[k].value);
  const mounts = [...$("pool-mounts").querySelectorAll("div.mount")].map((r) => {
    const m = { mountpoint: r.querySelector("[name=mountpoint]").value.trim(), fstype: r.querySelector("[name=fstype]").value };
    for (const k of ["min_size_gib", "max_size_gib"]) { const v = r.querySelector("[name=" + k + "]").value; if (v !== "") m[k] = Number(v); }
    const ssd = r.querySelector("[name=ssd]").value; if (ssd) m.ssd = ssd === "true";
    return m;
  });
  const body = { labels, rules, mounts };
  try {
    const r = editingPool ? await api("PUT", "/api/pools/" + editingPool.name, body) : await api("POST", "/api/pools", Object.assign({ name: f.name.value.trim() }, body));
    f.hidden = true;
    say("Pool saved" + (r.relabel_queued ? ". " + r.relabel_queued + " running workers will get the new labels." : ""), "ok"); await load();
  } catch (e) { say(e.message, "err"); }
};

async function deletePool(p) {
  say("");
  if (!confirm("Delete pool " + p.name + "?")) return;
  try { await api("DELETE", "/api/pools/" + encodeURIComponent(p.name)); say("Pool " + p.name + " deleted", "ok"); await load(); }
  catch (e) { say(e.message, "err"); }
}

start(load);
