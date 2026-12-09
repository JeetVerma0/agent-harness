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
    for (const role of Object.keys(roles)) {
      el("model-role").add(new Option(role, role));
      el("profile-role").add(new Option(role, role));
    }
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

let management = false;
let activeWork = null;
let workBusy = false;
const workActions = {
  packet: ["work-send", "model", "digest", "Authorize Codex request"],
  "model-paused": ["work-send", "model", "digest", "Authorize model retry"],
  replan: ["work-replan", null, null, "Prepare a smaller planning request"],
  repair: ["work-repair", "workflow", "digest", "Approve one scoped correction"],
  plan: ["work-build", "model", "result_digest", "Approve plan and build"],
  "resume-build": ["work-build", "workflow", "digest", "Resume approved scope"],
  validate: ["work-validate", null, null, "Validate changes"],
  integrate: ["work-integrate", "integration", "digest", "Approve and commit"]
};
const phaseNames = {
  packet: "Review the exact packet before sending it to Codex.",
  plan: "Review the proposed edits and file scope before starting the workflow.",
  "model-running": "Codex is preparing the plan.",
  "model-paused": "The model request paused. A retry needs approval and budget.",
  replan: "The output contract was exceeded. Prepare a compact architecture or reduce the request scope.",
  repair: "A file exceeded its output contract. Authorize one final attempt for that file within the approved scope and budget.",
  building: "Applying the reviewed workflow in isolated worktrees.",
  "resume-build": "The workflow can resume within its existing scope.",
  validate: "The candidate is ready for combined sandbox validation.",
  validating: "The sandbox is validating the combined candidate.",
  integrate: "Review the validated diff. Approval creates a commit on the destination branch.",
  committing: "Git integration is in progress.",
  done: "The validated commit was created.",
  blocked: "Execution stopped. Check the failure before preparing another request."
};

function renderWork(view) {
  activeWork = view.id;
  const model = view.model;
  const routing = model.routing;
  const usage = view.usage;
  const plan = model.result;
  const workflowNodes = view.workflow?.nodes || [];
  const failedNode = workflowNodes.find((node) => ["failed", "retry"].includes(node.status) && node.artifact?.error);
  const taskError = failedNode ? `${failedNode.id}: ${failedNode.artifact.error}` : "";
  const failure = view.integration?.error || view.envelope_error || model.error;
  el("work-state").textContent = [
    view.description, phaseNames[view.phase], `${routing.mode} · ${routing.reason}`,
    `Destination ${view.destination}`, view.integration?.commit_oid, taskError, failure
  ].filter(Boolean).join(" · ");
  el("work-usage").textContent =
    `Reported: ${usage.input} input / ${usage.output} output · ${usage.cached} cached · ${usage.attempts} attempts · ${usage.reserved} reserved · ${usage.conservative} charged for unknown usage${usage.prior_charged ? ` · ${usage.prior_charged} charged before replanning` : ""} · ${usage.remaining} / ${usage.budget} budget remaining`;
  const receipt = view.integration?.receipt;
  const choice = model.model || {};
  const confirmation = choice.confirmed ? `confirmed ${choice.resolved}${choice.effort_resolved ? ` / ${choice.effort_resolved}` : ""}` : "effective model unverified";
  let detail = "";
  if (["packet", "model-paused"].includes(view.phase)) detail = model.packet;
  if (view.phase === "plan" && view.envelope) {
    const scope = view.envelope.inference;
    detail = [plan.summary,
      `Authorize bounded Codex implementation tasks within ${scope.budget} workflow tokens. One file per task (up to ${scope.file_bytes || 4096} UTF-8 bytes) and at most one corrective attempt per task.`,
      ...Object.entries(scope.contract).map(([field, value]) => `${field}: ${value}`),
      ...view.envelope.nodes.filter((node) => scope.tasks[node.id]).map((node) => {
        const task = scope.tasks[node.id];
        const owners = new Set(node.dependencies.map((id) => view.envelope.nodes.find((item) => item.id === id)?.input.target || id));
        return `${node.input.path} · ${task.role} · ${task.generation.model} · ${task.contract}${owners.size ? ` · after ${[...owners].join(", ")}` : ""}`;
      })
    ].join("\n\n");
  } else if (view.phase === "plan") {
    const edits = plan.steps.map((raw) => {
      try {
        const edit = JSON.parse(raw);
        return `${edit.path}\n${edit.before || "[new file]"}\n→\n${edit.after}`;
      } catch {
        return raw;
      }
    });
    detail = [plan.summary, ...edits].join("\n\n");
  }
  if (view.diff) detail = view.diff;
  el("packet").hidden = !detail;
  el("packet").textContent = detail;
  const taskStates = Object.fromEntries(workflowNodes.map((node) => [node.id, node]));
  const ai = Object.fromEntries((view.model_tasks || []).map((task) => [task.node, task]));
  list("work-nodes", [
    `AI ${routing.artifact === "architecture" ? "architecture" : "planning"} · ${model.route} · requested ${choice.requested || "configured Codex model"}${choice.effort_requested ? ` / ${choice.effort_requested}` : ""} · ${confirmation} · ${model.status}`,
    ...(view.workflow?.manifest.nodes || []).map((node) => {
      const task = ai[node.id];
      const observed = task?.attempts.at(-1);
      const use = observed?.attempts.at(-1);
      const requested = task ? `${task.generation.model}${task.generation.effort ? ` / ${task.generation.effort}` : ""}` : "";
      const actual = observed?.model?.confirmed ? `confirmed ${observed.model.resolved}${observed.model.effort_resolved ? ` / ${observed.model.effort_resolved}` : ""}` : "effective model unverified";
      const label = task ? `AI ${task.role} · Codex requested ${requested} · ${actual}${use ? ` · ${use.input ?? "unknown"} input / ${use.output ?? "unknown"} output · ${task.attempts.length} attempt(s) · ${use.latency_ms ?? "unknown"} ms` : ""}` : `${node.role} · deterministic`;
      const state = taskStates[node.id];
      const error = state?.artifact?.error || observed?.error;
      return `${node.id} · ${label} · ${state?.status}${error ? ` · ${error}` : ""}${node.dependencies.length ? ` ← ${node.dependencies.join(", ")}` : ""}`;
    }),
    ...(receipt ? [`Combined sandbox validation · ${receipt.passed ? "passed" : "failed"}`] : [])
  ]);
  const action = workActions[view.phase];
  const control = action ? button(action[3], () => advance(view)) : null;
  if (control) control.disabled = workBusy;
  el("work-actions").replaceChildren(...(control ? [control] : []));
}

async function advance(view) {
  if (workBusy) return;
  const current = generation;
  const [operation, section, binding] = workActions[view.phase];
  const fields = {id: view.id};
  if (section) Object.assign(fields, {version: view[section].version, digest: view.approval || view[section][binding]});
  workBusy = true;
  el("work-state").textContent = "Working… You can return to this request from Recent requests.";
  try {
    let next = await rpc(operation, fields);
    if (current !== generation) return;
    if (next.phase === "validate" && operation === "work-build") {
      el("work-state").textContent = "Validating the combined candidate…";
      next = await rpc("work-validate", {id: view.id});
    }
    if (current === generation) renderWork(next);
  } catch (error) {
    if (current === generation) status.textContent = error.message;
  } finally {
    workBusy = false;
    if (current === generation) {
      const controls = el("work-actions").querySelectorAll("button");
      for (const control of controls) control.disabled = false;
      await recent();
    }
  }
}

async function recent() {
  const selected = project.value;
  const items = await rpc("work-list");
  if (project.value !== selected) return;
  el("recent-work").replaceChildren(...items.map((item) =>
    button(item.description, async () => {
      const view = await rpc("work-show", {id: item.id});
      if (project.value === selected) renderWork(view);
    })));
}

async function selectProject() {
  if (!project.value) return;
  ++generation;
  el("prepare-request").disabled = true;
  if (management) await rpc("project-open");
  activeWork = null;
  el("work-state").textContent = "Describe a request or open a recent one.";
  el("work-actions").replaceChildren();
  el("work-usage").textContent = "";
  el("packet").hidden = true;
  list("work-nodes", []);
  const info = await rpc("project-info");
  el("project-info").textContent = `${info.repository || project.value} · branch ${info.branch || "unavailable"} · ${info.codex ? "Codex detected" : "Codex unavailable — run doctor"}`;
  el("prepare-request").disabled = !info.codex;
  await refresh();
  await recent();
}

async function projects(selected) {
  const response = await fetch("/projects", {cache: "no-store"});
  if (!response.ok) throw new Error("Open the one-time dashboard launch link.");
  const data = await response.json();
  management = data.management;
  project.replaceChildren(...data.projects.map((name) => new Option(name, name)));
  if (selected) project.value = selected;
  project.disabled = el("refresh").disabled = !data.projects.length;
  el("project-management").hidden = !management;
  el("project-management").open = !data.projects.length;
}

async function start() {
  const token = new URLSearchParams(location.hash.slice(1)).get("token");
  if (token) {
    history.replaceState(null, "", "/");
    csrf = (await post("/session", {token})).csrf;
    sessionStorage.setItem("ah_csrf", csrf);
  }
  await projects();
  function perform(operation) {
    return (...args) => operation(...args).catch((error) => { status.textContent = error.message; });
  }
  project.addEventListener("change", perform(selectProject));
  el("refresh").addEventListener("click", perform(async () => { await refresh(); await recent(); }));
  el("more").addEventListener("click", perform(graph));
  el("project-form").addEventListener("submit", perform(async (event) => {
    event.preventDefault();
    const form = Object.fromEntries(new FormData(event.currentTarget));
    await post("/rpc", {project: form.project, request: {op: form.op, path: form.path}});
    await projects(form.project);
    el("project-management").open = false;
    await selectProject();
  }));
  el("engineering").addEventListener("submit", perform(async (event) => {
    event.preventDefault();
    const current = generation;
    const form = Object.fromEntries(new FormData(event.currentTarget));
    for (const field of ["task_limit", "workflow_tokens"]) {
      if (form[field]) form[field] = Number(form[field]);
      else delete form[field];
    }
    el("prepare-request").disabled = true;
    try {
      renderWork(await rpc("work-propose", form));
      await recent();
    } finally {
      if (current === generation) el("prepare-request").disabled = false;
    }
  }));
  el("provider").addEventListener("submit", perform(async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    values.tokens = Number(values.tokens);
    await rpc("role-configure", values);
    await refresh();
  }));
  el("model-profile").addEventListener("submit", perform(async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    if (!values.model) delete values.model;
    if (!values.effort) delete values.effort;
    await rpc("role-model", values);
    status.textContent = "Model settings saved for future requests.";
  }));
  if (project.value) await selectProject();
  else status.textContent = management ? "Create a project or register an existing repository." : "No running project coordinators.";
  async function poll() {
    const current = generation;
    if (project.value && !document.hidden) {
      try {
        const data = await rpc("dashboard-overview");
        if (current === generation) monitoring(data);
        if (activeWork) {
          const view = await rpc("work-show", {id: activeWork});
          if (current === generation && (workBusy ? /running|building|validating|committing/.test(view.phase) : true)) {
            if (!workBusy && view.phase === "validate" && view.envelope) await advance(view);
            else renderWork(view);
          }
        }
      } catch (error) {
        if (current === generation) status.textContent = error.message;
      }
    }
    setTimeout(poll, 4000);
  }
  setTimeout(poll, 4000);
}
start().catch((error) => { status.textContent = error.message; });
