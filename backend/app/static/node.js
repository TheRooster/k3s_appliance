"use strict";
// One node in full. ?id=<node_id> shows a worker: status, software, hardware, disks, GPUs and its last 20 operations.
// ?admin=<node_id> shows an admin node: its services, its details and its removals. Each kind has the buttons of its card.
const KINDS = { remove_worker: "Deprovision", relabel_worker: "Relabel", reboot_worker: "Reboot", remove_admin: "Removal" };
const query = new URLSearchParams(location.search), adminId = query.get("admin"), id = adminId || query.get("id") || "";
let poolList = [];   // read by preconfig.js

function facts(rows) {
  const dl = el("dl", "facts");
  for (const [k, v, cls] of rows) dl.append(el("dt", "", k), el("dd", cls || "", v == null || v === "" ? "–" : String(v)));
  return dl;
}
const column = (title, ...body) => el("div", "", el("h3", "", title), ...body);

const stamp = (iso) => iso ? new Date(iso).toLocaleString() + " (" + ago(iso) + ")" : null;
const bytes = (n) => n == null ? null : n >= 2 ** 40 ? (n / 2 ** 40).toFixed(1) + " TiB" : n >= 2 ** 30 ? (n / 2 ** 30).toFixed(1) + " GiB" : Math.round(n / 2 ** 20) + " MiB";

// The parts every node shows: the name, a pill, a line under it, the buttons, the fact columns and the operations.
function header(name, pillNode, sub, buttons, columns, ops) {
  document.title = "K8S Appliance " + name;
  $("node-name").textContent = name;
  $("node-state").replaceChildren(pillNode || "");
  $("node-sub").textContent = sub;
  $("node-acts").replaceChildren(...buttons);
  $("columns").replaceChildren(...columns);
  const body = $("ops"); body.replaceChildren();
  for (const o of ops) {
    const state = tdNode(pill(o.state === "requested" ? "queued" : o.state, stateCls(o.state)));
    if (o.state === "running" && o.progress) state.append(el("small", "", o.progress));
    body.append(el("tr", "", td(KINDS[o.kind] || o.kind), state, td(o.message), td(o.created_by), when(o.created_at)));
  }
  finish(body, "No operation on this node yet.");
}

function showWorker({ node: n, pool_labels: labels, ops }) {
  const f = n.hw_facts || {}, pre = n.pre_config || {}, [text, cls] = workerState(n);
  $("node-note").hidden = !n.needs_reboot;
  $("node-note").textContent = n.needs_reboot ? "Runs " + n.boot_image + ". Pool " + n.pool + " has " + n.pool_image + ". Reboot to update." : "";
  header(nodeName(n), pill(text, cls), (waiting(n) ? "waiting for setup" : n.pool + " pool") + (f.ip ? ", " + f.ip : ""),
    workerButtons(n, ops.find(isOpen), openForm, load), [
      column("Status", facts([
        ["Status", n.status], ["Kubernetes", n.k8s_ready == null ? "not joined" : n.k8s_ready ? "Ready" : "Not ready"],
        ["Ready changed", stamp(n.k8s_ready_changed_at)], ["Last seen", stamp(n.last_seen_at)],
        ["Discovered", stamp(n.created_at)], ["Updated", stamp(n.updated_at)],
        ["SSH", f.ssh && n.status === "pre_config" ? f.ssh.state + (f.ssh.host_key ? ", " + f.ssh.host_key : "") : null, "mono"]])),
      column("Software", facts([
        ["Running image", waiting(n) ? imageOf(n) : n.boot_image || "not booted yet"],
        ["Pool image", waiting(n) ? null : n.pool_image],
        ["Pool", waiting(n) ? (n.pool_matches.length ? "fits " + n.pool_matches.join(", ") : "fits no pool") : n.pool],
        ["Labels", Object.entries(labels).map(([k, v]) => k + "=" + v).join("\n"), "pre mono"],
        ["Node ID", n.node_id, "mono"]])),
      hardwareColumn(f, n.current_mac, n.vendor)], ops);
  // Each mount names its disk by an identifier such as serial:S123 or uuid:7A1C.
  showDevices(f, (d) => (pre.mounts || []).filter((m) => ["serial", "wwn", "uuid", "partuuid", "md_uuid"].some((k) => d[k] && m.disk === k + ":" + d[k]))
    .map((m) => m.mountpoint + " (" + m.fstype + ")").join(", "));
}

// Workers and admin nodes report their hardware in the same format.
function hardwareColumn(f, mac, vendor) {
  return column("Hardware", facts([
    ["Model", f.model], ["CPU", f.cpu_cores && f.cpu_cores + " cores" + (f.cpu_mhz ? ", " + (f.cpu_mhz / 1000).toFixed(1) + " GHz" : "")],
    ["Arch", f.arch], ["Memory", bytes(f.memory_bytes)], ["MAC", mac, "mono"], ["Vendor", vendor],
    ["Other MACs", (f.other_macs || []).join("\n"), "pre mono"]]));
}

// The disk and GPU panels. mountOf(d) says where the device is mounted.
function showDevices(f, mountOf) {
  const disks = $("disks"); disks.replaceChildren();
  for (const d of f.disks || []) {
    const ids = ["serial", "wwn", "uuid", "partuuid", "md_uuid", "lv"].filter((k) => d[k]).map((k) => k + " " + d[k]).join("\n");
    disks.append(el("tr", "", td((d.parent ? "└ " : "") + d.name, "mono"), td(d.kind || "disk"), td(bytes(d.size_bytes)),
      td(d.rotational === true ? "HDD" : d.rotational === false ? "SSD" : ""),
      td([d.fstype, d.ptable ? "partition table" : "", d.held ? "in use by another device" : ""].filter(Boolean).join(", ")),
      td(ids, "pre mono"), td(mountOf(d))));
  }
  finish(disks, "The node reported no disk.");
  $("disk-panel").hidden = false;

  $("gpu-panel").hidden = !(f.gpus || []).length;
  $("gpus").replaceChildren(...(f.gpus || []).map((g) => el("tr", "", td(g.slot, "mono"), td(g.make), td(g.model),
    td([g.vendor_id, g.device_id].filter(Boolean).join(":"), "mono"), td(g.discrete ? "yes" : "no"))));
  finish($("gpus"), "");
}

// An admin node's services come from GET /api/status, as on the dashboard. Its k8s-node-sync reports its hardware.
function showAdmin({ node: n, last, ops }, status) {
  const [lights, errors] = components(n, status), [text, cls] = adminState(n, status), f = n.hw_facts || {};
  $("node-note").hidden = true;
  header(n.hostname, pill(text, cls), "admin node, " + n.internal_ip, adminButtons(n, ops.find(isOpen), last, load), [
      column("Services", el("div", "lights", ...lights), ...errors.map((e) => el("p", "err", e))),
      column("Details", facts([
        ["Hostname", n.hostname], ["Internal address", n.internal_ip + " on " + n.internal_iface, "mono"],
        ["OS", f.os], ["VRRP priority", n.vrrp_priority], ["Joined", stamp(n.joined_at)], ["Last report", stamp(n.seen_at)],
        ["SSH host key", n.fingerprint, "mono"], ["Node ID", n.node_id, "mono"]])),
      hardwareColumn(f, n.mac, n.vendor)], ops);
  showDevices(f, (d) => d.mountpoint || "");
}

async function load() {
  // start() treats a failed load as signed out, so an unknown node only shows a message.
  let got;
  try {
    got = adminId ? await Promise.all([api("GET", "/api/admin-nodes/" + encodeURIComponent(id)), readOr("Status", "/api/status", EMPTY_STATUS)])
      : await Promise.all([api("GET", "/api/nodes/" + encodeURIComponent(id)), readOr("Pool", "/api/pools", { pools: [] }).then((r) => r.pools)]);
  } catch (e) {
    if (e.message === "sign in again") throw e;
    say(e.message === "unknown node" || e.message === "unknown admin node" ? "No node has this id. A removed node has no record." : e.message, "err");
    for (const s of document.querySelectorAll("section")) s.hidden = true;
    return;
  }
  if (adminId) showAdmin(got[0], got[1]);
  else { poolList = got[1]; showWorker(got[0]); }
}

start(load, 15);
