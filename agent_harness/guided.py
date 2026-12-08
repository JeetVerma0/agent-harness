"""Compose the coordinator's existing, durable engineering approval stages."""

from __future__ import annotations

from typing import cast

from .engineering import compile_plan
from .git_change import git, source_head
from .integration import Integration
from .model_jobs import ModelJobs
from .workflow import Workflow, key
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
            phase = "model-paused"
        elif job.status == "cancelled":
            phase = "model-paused"
        if workflow:
            phase = {
                "completed": "validate",
                "failed": "blocked",
                "running": "building",
                "pausing": "building",
            }.get(str(workflow["status"]), "resume-build")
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
        attempts = self.models.attempts(job.id)
        reserved = (
            attempts[-1]["charged"] if attempts and job.status in {"running", "cancelling"} else 0
        )
        settled = attempts[:-1] if reserved else attempts
        return {
            "id": work,
            "phase": phase,
            "description": routed["description"],
            "destination": branch_name(work),
            "model": model,
            "workflow": workflow,
            "integration": integration,
            "diff": diff,
            "usage": {
                "input": sum(row["input"] or 0 for row in attempts),
                "output": sum(row["output"] or 0 for row in attempts),
                "reserved": reserved,
                "charged": sum(row["charged"] for row in settled),
                "conservative": sum(row["charged"] for row in settled if row["input"] is None),
                "unknown": sum(row["input"] is None and row["charged"] > 0 for row in settled),
                "remaining": max(
                    0,
                    int(cast(int, model["token_budget"])) - sum(row["charged"] for row in attempts),
                ),
            },
        }

    async def act(self, operation: str, work: str, version: int, digest: str) -> dict[str, object]:
        view = self.view(work)
        phase = view["phase"]
        job = self.models.job(work)
        if operation == "work-send":
            if phase not in {"packet", "model-paused"}:
                raise Denied("there is no pending model packet to send")
            approved = self.models.approve(work, version, digest)
            await self.models.run(work, approved.version)
        elif operation == "work-build":
            if phase not in {"plan", "resume-build"}:
                raise Denied("there is no reviewed plan to build")
            if phase == "plan":
                reviewed = cast(dict[str, object], view["model"])
                if reviewed["result_digest"] != digest or job.version != version:
                    raise Denied("the model plan changed; review it again")
                if job.status != "accepted":
                    self.models.accept(work, version, digest)
                proposed = compile_plan(self.models, self.workflow, work, work)
            else:
                proposed = cast(dict[str, object], view["workflow"])
                if (proposed["version"], proposed["digest"]) != (version, digest):
                    raise Denied("the workflow changed; review it again")
            if proposed["status"] != "approved":
                proposed = self.workflow.approve(
                    work, cast(int, proposed["version"]), cast(str, proposed["digest"])
                )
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
