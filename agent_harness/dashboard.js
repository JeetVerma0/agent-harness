"use strict";
const el = (id) => document.getElementById(id);
const project = el("projects");
const status = el("status");
let csrf = sessionStorage.getItem("ah_csrf") || "";
let edgeCursor = 0;
let reviewed = null;
let generation = 0;
let knownRoles = {};

async function post(path, body) {
  const response = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-AH-CSRF": csrf},
    body: JSON.stringify(body)
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

async function rpc(op, fields = {}) {
  return (await post("/rpc", {project: project.value, request: {op, ...fields}})).result;
}

function list(id, rows) {
  el(id).replaceChildren(...rows.map((text) => {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
  }));
}

function drawGraph(edges) {
  const canvas = el("graph-view");
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const preview = edges.slice(0, 18);
  const left = [...new Set(preview.map((edge) => edge.source))];
  const right = [...new Set(preview.map((edge) => edge.target))];
  canvas.height = Math.max(90, 26 * Math.max(left.length, right.length) + 48);
  ctx.font = "14px monospace";
  ctx.fillStyle = "#b9cce1";
  ctx.fillText(edges.length ? "Source" : "No indexed edges", 16, 23);
  if (!edges.length) return;
  ctx.fillText("Dependency", 630, 23);
  const row = (items, item) => 44 + 26 * items.indexOf(item);
  ctx.strokeStyle = "#679ac7";
  for (const edge of preview) {
    ctx.beginPath();
    ctx.moveTo(298, row(left, edge.source));
    ctx.bezierCurveTo(440, row(left, edge.source), 460, row(right, edge.target), 608, row(right, edge.target));
    ctx.stroke();
  }
  const label = (text) => text.length > 30 ? `${text.slice(0, 27)}…` : text;
  for (const name of left) ctx.fillText(label(name), 16, row(left, name) + 5);
  for (const name of right) ctx.fillText(label(name), 630, row(right, name) + 5);
}

async function graph() {
  const before = project.value;
  const current = generation;
  const data = await rpc("dashboard-graph", {after: edgeCursor});
  if (project.value !== before || current !== generation) return;
  drawGraph(data.edges);
  list("graph", data.edges.map((row) => `${row.source} → ${row.target}`));
  edgeCursor = data.cursor;
  el("more").disabled = !data.more;
}

function monitoring(data) {
  el("usage").textContent = `${data.usage.attempts} attempts · ${data.usage.charged} charged or reserved tokens · ${data.usage.unknown} unknown usage receipts`;
  list("by-role", data.by_role.map((row) => `${row.role} (${row.route}) · ${row.input} input (${row.cached} cached) · ${row.output} output · ${row.charged} charged or reserved · ${row.unknown} unknown`));
  list("activity", data.activity.map((row) => `${new Date(row.timestamp / 1e6).toLocaleTimeString()} · ${row.job}${row.node ? ` / ${row.node}` : ""}${row.role ? ` / ${row.role}` : ""} · ${row.status}`));
  list("security", data.security.length ? data.security.map((row) => `${row.integration} ${row.commit.slice(0, 10)} · ${row.ready_at_assessment ? "passed at assessment" : `${row.count} findings`} ${row.rules.join(", ")}`) : ["No release assessments recorded."]);
  el("index-status").textContent = data.index ? `Indexed revision ${data.index.revision.slice(0, 10)}` : "No persistent index. Targeted retrieval is available.";
  const resource = data.resources;
  el("resources").textContent = resource ?
    `${resource.operation} ${resource.id} · ${resource.peak_bytes === null ? "unknown memory peak" : `${(resource.peak_bytes / 1048576).toFixed(2)} MiB peak`} · ${resource.cpu_ns === null ? "unknown CPU usage" : `${(resource.cpu_ns / 1e9).toFixed(3)} s CPU`}` :
    "No validation resource receipts.";
  const settings = Object.fromEntries(data.model_settings.map((row) => [row.role, row]));
  list("roles", Object.entries(knownRoles).map(([role, item]) => {
    const configured = settings[role] || settings.project;
    return `${role} · ${data.active_roles.includes(role) ? "active" : "idle"} · ${configured ? `${configured.route} / ${configured.tokens} tokens per request` : "default route"} · ${item.instruction}`;
  }));
}

function button(label, action) {
  const control = document.createElement("button");
  control.textContent = label;
  control.addEventListener("click", () => {
    control.disabled = true;
    action().catch((error) => { status.textContent = error.message; }).finally(() => {
      control.disabled = false;
    });
  });
  return control;
}

async function refresh() {
  if (!project.value) return;
  const current = ++generation;
  const selectedProject = project.value;
  const data = await rpc("dashboard-overview");
  const roles = await rpc("workflow-roles");
  if (current !== generation) return;
  knownRoles = roles;
  if (el("model-role").options.length === 1) {
    for (const role of Object.keys(roles)) el("model-role").add(new Option(role, role));
  }
  list("git", data.history.map((row) => `${row.commit.slice(0, 10)} ${row.subject}`));
  monitoring(data);
  el("workflows").replaceChildren(...data.workflows.map((item) => {
    const row = document.createElement("div");
    const info = document.createElement("span");
    info.textContent = `${item.id} · ${item.status}`;
    row.append(info, button("Review", async () => {
      const selected = project.value;
      const detail = await rpc("workflow-show", {id: item.id});
      if (project.value !== selected) return;
      reviewed = {project: selected, id: item.id, version: detail.version, digest: detail.digest};
      const nodeStates = Object.fromEntries(detail.nodes.map((node) => [node.id, node.status]));
      list("workflow-dependencies", detail.manifest.nodes.map((node) =>
        `${node.id} · ${node.role} · ${nodeStates[node.id]}${node.dependencies.length ? ` ← ${node.dependencies.join(", ")}` : ""}`));
      el("detail").textContent = JSON.stringify(detail, null, 2);
    }));
    const choice = {
      proposed: ["Approve", "workflow-approve"],
      paused: ["Approve resume", "workflow-approve"],
      approved: ["Run", "workflow-run"],
      running: ["Pause", "workflow-pause"]
    }[item.status];
    if (choice) row.append(button(choice[0], async () => {
      if (project.value !== selectedProject) throw new Error("The selected project changed. Refresh first.");
      const values = {id: item.id, version: item.version};
      if (choice[1] === "workflow-approve") {
        if (!reviewed || reviewed.project !== project.value || reviewed.id !== item.id ||
            reviewed.version !== item.version) throw new Error("Review the current workflow first.");
        values.digest = reviewed.digest;
      }
      await rpc(choice[1], values);
      await refresh();
    }));
    return row;
  }));
  edgeCursor = 0;
  await graph();
  status.textContent = `Connected to ${project.value}`;
}

async function start() {
  const token = new URLSearchParams(location.hash.slice(1)).get("token");
  if (token) {
    history.replaceState(null, "", "/");
    csrf = (await post("/session", {token})).csrf;
    sessionStorage.setItem("ah_csrf", csrf);
  }
  const response = await fetch("/projects", {cache: "no-store"});
  if (!response.ok) throw new Error("Open the one-time launch link from the coordinator terminal.");
  const {projects} = await response.json();
  project.replaceChildren(...projects.map((name) => new Option(name, name)));
  if (!projects.length) {
    status.textContent = "No running project coordinators.";
    return;
  }
  project.disabled = el("refresh").disabled = false;
  project.addEventListener("change", () => {
    reviewed = null;
    el("detail").textContent = "";
    list("workflow-dependencies", []);
    el("packet").textContent = "";
    refresh().catch((error) => { status.textContent = error.message; });
  });
  el("refresh").addEventListener("click", () => refresh().catch((error) => {
    status.textContent = error.message;
  }));
  el("more").addEventListener("click", () => graph().catch((error) => {
    status.textContent = error.message;
  }));
  for (const [formId, operation] of [["engineering", "engineering-propose"], ["provider", "role-configure"]]) {
    const form = el(formId);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const current = generation;
      const values = Object.fromEntries(new FormData(form));
      if (formId === "provider") values.tokens = Number(values.tokens);
      try {
        const result = await rpc(operation, values);
        if (current !== generation) return;
        if (formId === "engineering") el("packet").textContent = JSON.stringify(result, null, 2);
        else await refresh();
      } catch (error) {
        if (current === generation) status.textContent = error.message;
      }
    });
  }
  await refresh();
  async function poll() {
    const current = generation;
    if (project.value && !document.hidden) {
      try {
        const data = await rpc("dashboard-overview");
        if (current === generation) monitoring(data);
      } catch (error) {
        if (current === generation) status.textContent = error.message;
      }
    }
    setTimeout(poll, 4000);
  }
  setTimeout(poll, 4000);
}
start().catch((error) => { status.textContent = error.message; });
