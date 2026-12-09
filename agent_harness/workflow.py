"""Versioned role handoffs and a durable, bounded DAG scheduler."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict, cast

from .changes import FILE_BYTES, REVIEWED_FILE_BYTES, LocalChanges
from .git_change import OID, change_path, source_head
from .model_jobs import ModelJobs
from .repository_index import RepositoryIndex
from .sensitive import SECRET
from .workspace import Denied

KEY = re.compile(r"[A-Za-z0-9_-]{1,48}")


@dataclass(frozen=True)
class Role:
    instruction: str
    operation: str
    inputs: frozenset[str]
    outputs: frozenset[str]


ROLES = {
    "requirements": Role(
        "Record the owner's observable success checks.",
        "criteria",
        frozenset({"checks"}),
        frozenset({"checks"}),
    ),
    "architecture": Role(
        "Resolve module neighbors for the requested boundary.",
        "boundary",
        frozenset({"path"}),
        frozenset({"path", "neighbors"}),
    ),
    "planning": Role(
        "Resolve approved context for the requested implementation question.",
        "context",
        frozenset({"query"}),
        frozenset({"query", "chunks", "overlay"}),
    ),
    "backend": Role(
        "Prepare an approved change to one server-side source file.",
        "patch",
        frozenset({"path", "expected", "replacement"}),
        frozenset({"change", "tree", "path"}),
    ),
    "frontend": Role(
        "Prepare an approved change to one client-side source file.",
        "patch",
        frozenset({"path", "expected", "replacement"}),
        frozenset({"change", "tree", "path"}),
    ),
    "documentation": Role(
        "Prepare an approved documentation-only change.",
        "patch",
        frozenset({"path", "expected", "replacement"}),
        frozenset({"change", "tree", "path"}),
    ),
    "testing": Role(
        "Run the base-owned validator on a fresh snapshot of the candidate.",
        "test",
        frozenset({"target"}),
        frozenset({"change", "tree", "passed"}),
    ),
    "review": Role(
        "Inspect the exact candidate diff and record its evidence digest.",
        "review",
        frozenset({"target"}),
        frozenset({"change", "tree", "diff_digest"}),
    ),
    "security": Role(
        "Enforce the private-path and credential policy on the proposed tree.",
        "scan",
        frozenset({"target"}),
        frozenset({"change", "tree", "scanned_files"}),
    ),
    "orchestrator": Role(
        "Validate dependencies and dispatch ready work under quotas.",
        "schedule",
        frozenset(),
        frozenset({"nodes"}),
    ),
}


class Node(TypedDict):
    id: str
    role: str
    dependencies: list[str]
    input: dict[str, Any]


class ModelTask(TypedDict):
    role: str
    contract: str
    generation: dict[str, object]


class Inference(TypedDict):
    budget: int
    contract: dict[str, str]
    tasks: dict[str, ModelTask]
    file_bytes: NotRequired[int]


class ResumeModel(Denied):
    """A provider turn requires renewed approval before it can be attempted."""


class Manifest(TypedDict):
    branch: str
    plan: str | None
    nodes: list[Node]
    combined_validation: NotRequired[bool]
    inference: NotRequired[Inference]


def key(value: object) -> str:
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise Denied("invalid workflow identifier")
    return value


def read_manifest(text: str) -> Manifest:
    try:
        data = json.loads(text)
    except ValueError as error:
        raise Denied("workflow manifest is not JSON") from error
    if (
        not isinstance(data, dict)
        or not {"branch", "plan", "nodes"} <= data.keys()
        or not data.keys() <= {"branch", "plan", "nodes", "combined_validation", "inference"}
        or ("combined_validation" in data and data["combined_validation"] is not True)
        or (
            "inference" in data
            and (not isinstance(data["inference"], dict) or not data.get("combined_validation"))
        )
    ):
        raise Denied("workflow manifest does not match version one")
    branch, plan, nodes = data["branch"], data["plan"], data["nodes"]
    if not isinstance(branch, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9/_-]{0,100}", branch):
        raise Denied("invalid workflow branch")
    if plan is not None:
        key(plan)
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= 32:
        raise Denied("workflow exceeds its 32-node bound")
    names: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict) or node.keys() != {"id", "role", "dependencies", "input"}:
            raise Denied("invalid workflow node schema")
        name = key(node["id"])
        role_name = node["role"]
        if name in names or not isinstance(role_name, str) or role_name not in ROLES:
            raise Denied("duplicate node or unknown role")
        role = ROLES[role_name]
        if role.operation == "schedule":
            raise Denied("only the coordinator schedules workflows")
        names.add(name)
        dependencies, payload = node["dependencies"], node["input"]
        if not isinstance(dependencies, list) or len({key(item) for item in dependencies}) != len(
            dependencies
        ):
            raise Denied("invalid workflow dependencies")
        if not isinstance(payload, dict) or payload.keys() != role.inputs:
            raise Denied("role input does not match its contract")
        check_role(role, role_name, payload, dependencies)
    typed = cast(list[Node], nodes)
    index = {node["id"]: node for node in typed}
    done: set[str] = set()
    while len(done) < len(typed):
        ready = {node["id"] for node in typed if set(node["dependencies"]) <= done} - done
        if not ready:
            raise Denied("workflow dependencies contain a cycle or unknown node")
        done.update(ready)
    for node in typed:
        target = node["input"].get("target")
        if target is not None and ROLES[index[target]["role"]].operation != "patch":
            raise Denied("review, testing and security targets must produce a candidate")
    manifest: Manifest = {"branch": branch, "plan": plan, "nodes": typed}
    if data.get("combined_validation"):
        manifest["combined_validation"] = True
    if "inference" in data:
        if data["inference"].get("file_bytes", FILE_BYTES) not in (FILE_BYTES, REVIEWED_FILE_BYTES):
            raise Denied("invalid reviewed model file limit")
        manifest["inference"] = cast(Inference, data["inference"])
    return manifest


def check_role(
    role: Role, role_name: str, payload: dict[str, Any], dependencies: list[str]
) -> None:
    for name, value in payload.items():
        if name == "checks":
            if (
                not isinstance(value, list)
                or not 1 <= len(value) <= 8
                or not all(isinstance(item, str) and 1 <= len(item) <= 240 for item in value)
            ):
                raise Denied("invalid acceptance checks")
        elif not isinstance(value, str) or not value:
            raise Denied("role inputs must contain nonempty text")
    if "path" in payload:
        change_path(payload["path"])
    if role.operation == "patch":
        if not OID.fullmatch(payload["expected"]) or len(payload["replacement"].encode()) > 4096:
            raise Denied("invalid candidate blob or replacement")
        suffixes = {
            "backend": (".py",),
            "frontend": (".js", ".jsx", ".ts", ".tsx", ".css", ".html"),
            "documentation": (".md", ".txt"),
        }
        if not payload["path"].endswith(suffixes[role_name]):
            raise Denied("candidate path falls outside the role's scope")
    if "target" in payload and payload["target"] not in dependencies:
        raise Denied("candidate must arrive from a declared predecessor")


def approved_digest(manifest: str, revision: str, overlay: str) -> str:
    return hashlib.sha256(json.dumps([1, manifest, revision, overlay]).encode()).hexdigest()


def scope(node: Node, nodes: dict[str, Node]) -> str | None:
    payload = node["input"]
    if "target" in payload:
        return str(nodes[payload["target"]]["input"]["path"])
    path = payload.get("path")
    return str(path) if path is not None else None


class Workflow:
    def __init__(
        self, db: sqlite3.Connection, changes: LocalChanges, models: ModelJobs | None = None
    ) -> None:
        self.db = db
        self.changes = changes
        self.models = models
        self.background: dict[str, asyncio.Task[dict[str, object]]] = {}
        self.index = RepositoryIndex(db)
        self.active: set[str] = set()
        self.refreshing = False

    def row(self, name: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM workflow WHERE id=?", (name,)).fetchone()
        if row is None:
            raise Denied("workflow does not exist")
        return cast(sqlite3.Row, row)

    def submit(
        self, name: str, manifest: str, *, committed: str | None = None, compiled: bool = False
    ) -> dict[str, object]:
        key(name)
        if len(manifest.encode()) > 12_288 or SECRET.search(manifest.encode()):
            raise Denied("workflow manifest is too large or contains a likely credential")
        plan = read_manifest(manifest)
        if plan.get("combined_validation") and not compiled:
            raise Denied("combined-only validation requires the reviewed plan compiler")
        if (
            plan["plan"] is not None
            and self.db.execute(
                "SELECT 1 FROM model_job WHERE id=? AND route='codex' AND status='accepted'",
                (plan["plan"],),
            ).fetchone()
            is None
        ):
            raise Denied("the model plan must be accepted in this project")
        if committed is None:
            state = self.db.execute("SELECT revision,overlay FROM repo_index_state").fetchone()
            if state is None:
                raise Denied("index the project before proposing a workflow")
            revision, overlay = state
        else:
            revision, overlay = committed, "committed"
        if source_head(self.changes.source, plan["branch"]) != revision:
            raise Denied("workflow base changed before submission")
        canonical = json.dumps(plan, sort_keys=True)
        digest = approved_digest(canonical, revision, overlay)
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO workflow VALUES(?,?,?,?,?,1,'proposed')",
                (name, canonical, digest, overlay, revision),
            )
            if inserted.rowcount:
                self.db.executemany(
                    "INSERT INTO workflow_node VALUES(?,?,'pending',NULL)",
                    [(name, node["id"]) for node in plan["nodes"]],
                )
                self.event(name, None, "proposed")
            elif self.row(name)["digest"] != digest:
                raise Denied("workflow key already binds another manifest or index snapshot")
        return self.view(name)

    def event(self, name: str, node: str | None, state: str) -> None:
        self.db.execute(
            "INSERT INTO workflow_event(workflow,node,status,timestamp) VALUES(?,?,?,?)",
            (name, node, state, time.time_ns()),
        )

    def view(self, name: str) -> dict[str, object]:
        row = self.row(name)
        manifest = read_manifest(row["manifest"])
        routing = self.db.execute(
            "SELECT scope FROM role_request WHERE job=?", (manifest["plan"],)
        ).fetchone()
        tasks = [
            {"id": r[0], "status": r[1], "artifact": json.loads(r[2]) if r[2] else None}
            for r in self.db.execute(
                "SELECT id,status,artifact FROM workflow_node WHERE workflow=? ORDER BY id", (name,)
            )
        ]
        return {
            "id": name,
            "digest": row["digest"],
            "version": row["version"],
            "status": row["status"],
            "revision": row["revision"],
            "overlay": row["overlay"],
            "manifest": manifest,
            "routing": json.loads(routing[0]) if routing and routing[0] else None,
            "nodes": tasks,
        }

    def history(self, name: str, after: int) -> list[dict[str, object]]:
        self.row(name)
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT seq,node,status,timestamp FROM workflow_event WHERE workflow=? AND seq>? "
                "ORDER BY seq LIMIT 100",
                (name, after),
            )
        ]

    def transition(self, name: str, state: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE workflow SET version=version+1,status=? WHERE id=?", (state, name)
            )
            self.event(name, None, state)

    def approve(self, name: str, version: int, digest: str) -> dict[str, object]:
        row = self.row(name)
        if (
            row["version"] != version
            or row["digest"] != digest
            or row["status"] not in {"proposed", "paused"}
        ):
            raise Denied("current workflow approval required")
        self.fresh(row)
        if row["status"] == "paused":
            with self.db:
                self.db.execute(
                    "UPDATE workflow_node SET status='pending' WHERE workflow=? AND status='retry'",
                    (name,),
                )
        self.transition(name, "approved")
        return self.view(name)

    def fresh(self, row: sqlite3.Row) -> None:
        if row["overlay"] == "committed":
            branch = read_manifest(row["manifest"])["branch"]
            if source_head(self.changes.source, branch) != row["revision"]:
                raise Denied("workflow committed base changed")
            return
        current = self.db.execute("SELECT revision,overlay FROM repo_index_state").fetchone()
        if current is None or (current["revision"], current["overlay"]) != (
            row["revision"],
            row["overlay"],
        ):
            raise Denied("workflow context snapshot changed")

    def node_state(
        self, name: str, node: str, state: str, artifact: dict[str, object] | None = None
    ) -> None:
        with self.db:
            self.db.execute(
                "UPDATE workflow_node SET status=?, artifact=? WHERE workflow=? AND id=?",
                (state, json.dumps(artifact) if artifact is not None else None, name, node),
            )
            self.event(name, node, state)

    def change_id(self, workflow: str, task: str) -> str:
        return "flow-" + hashlib.sha256(f"{workflow}\0{task}".encode()).hexdigest()[:32]

    async def perform(self, name: str, branch: str, revision: str, node: Node) -> dict[str, object]:
        payload = node["input"]
        operation = ROLES[node["role"]].operation
        match operation:
            case "criteria":
                return {"checks": list(payload["checks"])}
            case "boundary":
                path = str(payload["path"])
                return {"path": path, "neighbors": self.index.linked([path])}
            case "context":
                packet = self.index.packet(payload["query"], "graph", 3072)
                return {
                    "query": payload["query"],
                    "chunks": packet["chunks"],
                    "overlay": packet["overlay"],
                }
            case "patch":
                if source_head(self.changes.source, branch) != revision:
                    raise Denied("source branch differs from the approved workflow revision")
                identifier = self.change_id(name, node["id"])
                manifest = read_manifest(self.row(name)["manifest"])
                inference = manifest.get("inference")
                replacement = payload["replacement"]
                file_bytes = FILE_BYTES
                if inference is not None and node["id"] in inference["tasks"]:
                    from .hierarchy import execute

                    if self.models is None:
                        raise Denied("Model scheduler is unavailable")
                    replacement = await execute(
                        self.models, self, name, branch, revision, node, manifest
                    )
                    file_bytes = inference.get("file_bytes", FILE_BYTES)
                candidate = await self.changes.prepare(
                    identifier,
                    branch,
                    payload["path"],
                    payload["expected"],
                    replacement,
                    reviewed_file_bytes=file_bytes,
                )
                if (
                    candidate.status not in {"prepared", "validated", "approved", "committed"}
                    or not candidate.tree
                ):
                    raise Denied(candidate.error or "candidate was empty or failed")
                return {"change": identifier, "tree": candidate.tree, "path": candidate.path}
        identifier = self.change_id(name, str(payload["target"]))
        candidate = self.changes.get(identifier)
        if not candidate.tree:
            raise Denied("candidate tree is unavailable")
        tree = candidate.tree
        result: dict[str, object] = {"change": identifier, "tree": tree}
        if operation == "test":
            if read_manifest(self.row(name)["manifest"]).get("combined_validation"):
                return result | {"passed": None}
            if candidate.status == "prepared":
                candidate = await self.changes.validate(identifier)
            if candidate.status not in {"validated", "approved", "committed"}:
                raise Denied(candidate.error or "candidate validation failed")
            result["passed"] = True
        elif operation == "review":
            diff = self.changes.diff(identifier)
            result["diff_digest"] = hashlib.sha256(diff.encode()).hexdigest()
        elif operation == "scan":
            result["scanned_files"] = len(self.changes.broker(candidate).entries(tree, scan=True))
        else:
            raise Denied("unsupported role operation")
        return result

    async def execute(self, name: str, branch: str, revision: str, node: Node) -> None:
        await asyncio.sleep(0)
        try:
            artifact = await self.perform(name, branch, revision, node)
            if artifact.keys() != ROLES[node["role"]].outputs:
                raise Denied("role output does not match its contract")
        except ResumeModel as error:
            self.node_state(name, node["id"], "retry", {"error": str(error)})
        except (Denied, OSError, TimeoutError) as error:
            self.node_state(
                name,
                node["id"],
                "failed",
                {"error": str(error) if isinstance(error, Denied) else "operation failed"},
            )
        else:
            self.node_state(name, node["id"], "completed", artifact)

    async def run(self, name: str, version: int) -> dict[str, object]:
        row = self.row(name)
        if row["version"] != version or row["status"] != "approved":
            raise Denied("approve the current workflow first")
        self.fresh(row)
        if self.active or self.refreshing:
            raise Denied("the project scheduler or index is busy")
        self.active.add(name)
        self.transition(name, "running")
        manifest = read_manifest(row["manifest"])
        inference = manifest.get("inference")
        model_nodes = inference["tasks"] if inference else {}
        deadline = time.monotonic() + 900
        index = {node["id"]: node for node in manifest["nodes"]}
        try:
            while self.row(name)["status"] == "running":
                status = dict(
                    self.db.execute("SELECT id,status FROM workflow_node WHERE workflow=?", (name,))
                )
                if "retry" in status.values() or (model_nodes and time.monotonic() >= deadline):
                    self.pause(name)
                    break
                while blocked := [
                    task
                    for task, state in status.items()
                    if state == "pending"
                    and any(
                        status[dep] in {"failed", "blocked"} for dep in index[task]["dependencies"]
                    )
                ]:
                    for task in blocked:
                        self.node_state(name, task, "blocked")
                        status[task] = "blocked"
                ready = [
                    node
                    for node in manifest["nodes"]
                    if status[node["id"]] == "pending"
                    and all(status[dep] == "completed" for dep in node["dependencies"])
                ]
                if not ready:
                    self.transition(
                        name,
                        "failed" if any(s != "completed" for s in status.values()) else "completed",
                    )
                    break
                batch = [ready[0]]
                first = scope(ready[0], index)
                for other in ready[1:]:
                    if ready[0]["id"] in model_nodes and other["id"] in model_nodes:
                        continue
                    if first is not None and scope(other, index) == first:
                        continue
                    if ready[0]["role"] == other["role"] == "testing":
                        continue
                    batch.append(other)
                    break
                self.fresh(row)
                for node in batch:
                    self.node_state(name, node["id"], "running")
                async with asyncio.TaskGroup() as tasks:
                    for node in batch:
                        tasks.create_task(
                            self.execute(name, manifest["branch"], row["revision"], node)
                        )
        finally:
            self.active.remove(name)
            if self.row(name)["status"] in {"running", "pausing"}:
                self.pause(name)
        return self.view(name)

    async def start_background(self, name: str, version: int) -> None:
        if self.background or self.active or self.refreshing:
            raise Denied("the project scheduler or index is busy")
        job = asyncio.create_task(self.run(name, version))
        self.background[name] = job

        def finished(task: asyncio.Task[dict[str, object]]) -> None:
            self.background.pop(name, None)
            if not task.cancelled():
                task.exception()

        job.add_done_callback(finished)
        await asyncio.sleep(0)

    async def stop_background(self) -> None:
        jobs = tuple(self.background.values())
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    def request_pause(self, name: str, version: int) -> dict[str, object]:
        row = self.row(name)
        if row["version"] != version or row["status"] != "running":
            raise Denied("current running workflow version required")
        self.transition(name, "pausing")
        return self.view(name)

    def pause(self, name: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE workflow_node SET status='pending' WHERE workflow=? AND status='running'",
                (name,),
            )
        self.transition(name, "paused")

    def recover(self) -> None:
        for row in self.db.execute(
            "SELECT id FROM workflow WHERE status IN ('running','pausing')"
        ).fetchall():
            self.pause(row[0])
