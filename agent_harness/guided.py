"""Compose the coordinator's existing, durable engineering approval stages."""

from __future__ import annotations

import json
from typing import cast

from .engineering import MAX_HIERARCHY_TASKS, Routing, compile_plan, propose
from .git_change import git, source_head
from .hierarchy import envelope_digest, needs_revision, preview, repair_target, task_id, usage_rows
from .integration import Integration
from .model_jobs import ModelJobs
from .workflow import Manifest, Workflow, key, read_manifest
from .workspace import Denied


def branch_name(work: str) -> str:
    return f"harness/{work}"


class Guided:
    def __init__(self, models: ModelJobs, workflow: Workflow, integration: Integration) -> None:
        self.models = models
        self.workflow = workflow
        self.integration = integration
        self.db = models.db

    def list(self) -> list[dict[str, object]]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT j.id,j.status AS model_status,w.status AS workflow_status,"
                "i.status AS integration_status,json_extract(r.scope,'$.description') AS description "
                "FROM model_job j JOIN role_request r ON r.job=j.id "
                "LEFT JOIN workflow w ON w.id=j.id LEFT JOIN integration i ON i.id=j.id "
                "WHERE CASE WHEN json_valid(r.scope) THEN json_extract(r.scope,'$.guided') END=1 "
                "ORDER BY j.rowid DESC LIMIT 30"
            )
        ]

    def view(self, work: str) -> dict[str, object]:
        key(work)
        job = self.models.job(work)
        model = self.models.view(job)
        scope = model["routing"]
        if not isinstance(scope, dict) or scope.get("guided") is not True:
            raise Denied("request is outside the guided workspace")
        for attempt in cast(list[dict[str, object]], model["attempts"]):
            attempt.pop("thread", None)
            attempt.pop("turn", None)
        routed = cast(dict[str, object], scope)
        workflow = (
            self.workflow.view(work)
            if self.db.execute("SELECT 1 FROM workflow WHERE id=?", (work,)).fetchone()
            else None
        )
        integration = (
            self.integration.view(work)
            if self.db.execute("SELECT 1 FROM integration WHERE id=?", (work,)).fetchone()
            else None
        )
        phase = "packet"
        if job.status in {"completed", "accepted"}:
            phase = "plan"
        elif job.status in {"running", "cancelling"}:
            phase = "model-running"
        elif job.status == "paused":
            phase = "replan" if needs_revision(job.error or "") else "model-paused"
        elif job.status == "cancelled":
            phase = "model-paused"
        if workflow:
            phase = {
                "completed": "validate",
                "failed": "blocked",
                "running": "building",
                "pausing": "building",
            }.get(str(workflow["status"]), "resume-build")
            if phase == "blocked" and repair_target(self.models, self.workflow, work):
                phase = "repair"
        architecture = routed.get("artifact") == "architecture"
        envelope: Manifest | None = None
        envelope_error = None
        if architecture and phase == "plan":
            try:
                envelope = preview(self.models, self.workflow, work)
            except Denied as error:
                phase, envelope_error = "blocked", str(error)
        elif architecture and workflow:
            envelope = read_manifest(self.workflow.row(work)["manifest"])
        diff = None
        if integration:
            stage = str(integration["status"])
            phase = {
                "prepared": "validate",
                "validating": "validating",
                "validated": "integrate",
                "approved": "integrate",
                "integrated": "done",
                "applying": "committing",
                "preparing": "validate",
            }.get(stage, "blocked")
            if stage in {"validated", "approved", "integrated"}:
                row = self.integration.row(work)
                diff = (
                    self.integration.broker(row)
                    .command(
                        "diff",
                        "--no-ext-diff",
                        "--no-textconv",
                        row["base"],
                        row["tree"],
                        "--",
                    )
                    .decode("utf-8", "replace")[:48000]
                )
        grouped = (
            usage_rows(self.models, work)
            if architecture
            else [(job.id, row) for row in self.models.attempts(job.id)]
        )
        running = {
            name for name, _ in grouped if self.models.job(name).status in {"running", "cancelling"}
        }
        waiting = {(name, self.models.attempts(name)[-1]["number"]) for name in running}
        reserved = sum(row["charged"] for name, row in grouped if (name, row["number"]) in waiting)
        settled = [row for name, row in grouped if (name, row["number"]) not in waiting]
        tasks = []
        if envelope:
            for node, policy in envelope["inference"]["tasks"].items():
                variants = []
                for variant in (0, 1, 2):
                    name = task_id(work, node, variant)
                    if not self.db.execute(
                        "SELECT 1 FROM model_job WHERE id=?", (name,)
                    ).fetchone():
                        continue
                    child = self.models.view(self.models.job(name))
                    variants.append(
                        {
                            "status": child["status"],
                            "model": child["model"],
                            "error": child["error"],
                            "context_bytes": len(str(child["packet"]).encode()),
                            "attempts": [
                                {k: v for k, v in row.items() if k not in {"thread", "turn"}}
                                for row in self.models.attempts(name)
                            ],
                        }
                    )
                tasks.append(
                    {
                        "node": node,
                        "role": policy["role"],
                        "generation": policy["generation"],
                        "attempts": variants,
                    }
                )
        budget = int(
            cast(int, routed["workflow_tokens"] if architecture else model["token_budget"])
        )
        prior = int(cast(int, routed.get("prior_charged", 0))) if architecture else 0
        return {
            "id": work,
            "phase": phase,
            "description": routed["description"],
            "destination": branch_name(work),
            "model": model,
            "workflow": workflow,
            "integration": integration,
            "diff": diff,
            "envelope": envelope,
            "envelope_error": envelope_error,
            "approval": envelope_digest(envelope, str(model["result_digest"]))
            if envelope and phase == "plan"
            else None,
            "model_tasks": tasks,
            "usage": {
                "input": sum(row["input"] or 0 for row in settled),
                "output": sum(row["output"] or 0 for row in settled),
                "cached": sum(row["cached"] or 0 for row in settled),
                "attempts": len(grouped),
                "budget": budget,
                "reserved": reserved,
                "charged": sum(row["charged"] for row in settled),
                "prior_charged": prior,
                "conservative": sum(row["charged"] for row in settled if row["input"] is None),
                "unknown": sum(row["input"] is None and row["charged"] > 0 for row in settled),
                "remaining": max(0, budget - prior - sum(row["charged"] for _, row in grouped)),
            },
        }

    async def act(self, operation: str, work: str, version: int, digest: str) -> dict[str, object]:
        view = self.view(work)
        phase = view["phase"]
        job = self.models.job(work)
        if operation == "work-replan":
            scope = cast(dict[str, object], self.models.view(job)["routing"])
            if phase != "replan" or scope.get("artifact") == "architecture":
                raise Denied(
                    "Use a narrower request for this failure; the prior packet cannot be repeated"
                )
            if source_head(self.workflow.changes.source, str(scope["branch"])) != scope["revision"]:
                raise Denied("The source revision changed; prepare a fresh request")
            revised = "split-" + work[:40]
            policy = cast(dict[str, object], scope["generation"])
            selection = str(scope["selection"])
            propose(
                self.models,
                self.workflow,
                revised,
                str(scope["branch"]),
                str(scope["description"]),
                "",
                Routing(
                    mode="full" if scope["mode"] == "full" else "standard",
                    guided=True,
                    hierarchical=True,
                    indexing="skip",
                    paths=tuple(cast(list[str], scope["paths"])),
                    selection=selection,
                    roles=tuple(cast(list[str], scope["roles"]))
                    if selection != "automatic"
                    else (),
                    model=str(policy["model"]),
                    effort=str(policy["effort"]),
                    workflow_tokens=int(cast(int, scope.get("explicit_workflow_tokens", 0))),
                    task_limit=int(cast(int, scope.get("task_limit", MAX_HIERARCHY_TASKS))),
                    replan_from=work,
                ),
            )
            return self.view(revised)
        if operation == "work-repair":
            target = repair_target(self.models, self.workflow, work)
            row = self.workflow.row(work)
            if (
                phase != "repair"
                or not target
                or (row["version"], row["digest"]) != (version, digest)
            ):
                raise Denied("Current scoped repair approval required")
            self.workflow.fresh(row)
            with self.db:
                self.db.execute(
                    "UPDATE workflow_node SET status='pending',artifact=NULL WHERE workflow=? AND (id=? OR status='blocked')",
                    (work, target),
                )
                self.workflow.event(work, target, "repair-authorized")
                self.workflow.transition(work, "approved")
            await self.workflow.start_background(work, version + 1)
        elif operation == "work-send":
            if phase not in {"packet", "model-paused"}:
                raise Denied("there is no pending model packet to send")
            approved = self.models.approve(work, version, digest)
            await self.models.run(work, approved.version)
        elif operation == "work-build":
            if phase not in {"plan", "resume-build"}:
                raise Denied("there is no reviewed plan to build")
            if phase == "plan":
                reviewed = cast(dict[str, object], view["model"])
                envelope = cast(Manifest | None, view["envelope"])
                binding = view["approval"] if envelope else reviewed["result_digest"]
                if binding != digest or job.version != version:
                    raise Denied("the model plan changed; review it again")
                if job.status != "accepted":
                    self.models.accept(work, version, str(reviewed["result_digest"]))
                if envelope:
                    routed = cast(dict[str, str], reviewed["routing"])
                    proposed = self.workflow.submit(
                        work, json.dumps(envelope), committed=routed["revision"], compiled=True
                    )
                else:
                    proposed = compile_plan(self.models, self.workflow, work, work)
            else:
                proposed = cast(dict[str, object], view["workflow"])
                if (proposed["version"], proposed["digest"]) != (version, digest):
                    raise Denied("the workflow changed; review it again")
            if proposed["status"] != "approved":
                proposed = self.workflow.approve(
                    work, cast(int, proposed["version"]), cast(str, proposed["digest"])
                )
            if cast(dict[str, object], proposed["manifest"]).get("inference"):
                await self.workflow.start_background(work, cast(int, proposed["version"]))
            else:
                await self.workflow.run(work, cast(int, proposed["version"]))
        elif operation == "work-validate":
            if phase != "validate":
                raise Denied("the candidate is not ready for validation")
            workflow = self.workflow.row(work)
            scope = cast(dict[str, object], self.models.view(job)["routing"])
            source = self.workflow.changes.source
            base = str(workflow["revision"])
            if source_head(source, str(scope["branch"])) != base:
                raise Denied("the source branch moved; prepare and review a fresh request")
            target = branch_name(work)
            try:
                current = source_head(source, target)
            except Denied:
                git(
                    "--git-dir",
                    str(source / ".git"),
                    "update-ref",
                    f"refs/heads/{target}",
                    base,
                    "0" * len(base),
                )
            else:
                if current != base:
                    raise Denied("the proposed destination branch moved")
            prepared = self.integration.propose(work, work, target)
            if prepared["status"] == "prepared":
                await self.integration.validate(work)
        elif operation == "work-integrate":
            if phase != "integrate":
                raise Denied("the candidate has no pending integration approval")
            reviewed = cast(dict[str, object], view["integration"])
            if (reviewed["version"], reviewed["digest"]) != (version, digest):
                raise Denied("the validated candidate changed; review it again")
            scope = cast(dict[str, object], self.models.view(job)["routing"])
            if source_head(self.workflow.changes.source, str(scope["branch"])) != reviewed["base"]:
                raise Denied("the source branch moved; prepare and review a fresh request")
            reviewed = self.integration.approve(work, version, digest)
            kind = "fix" if scope["mode"] == "fast" else "feat"
            self.integration.apply(
                work, cast(int, reviewed["version"]), f"{kind}: apply reviewed engineering request"
            )
        else:
            raise Denied("unknown guided action")
        return self.view(work)
