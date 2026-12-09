"""Offline CLI and private Unix-socket coordinator."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import socket
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import TypeAlias, cast
from uuid import uuid4

from . import dependency, engineering
from .backup import create_backup, restore_backup, revoke_recipient
from .changes import ChangeEvent, ChangeView, LocalChanges, view
from .codex_provider import CodexConfig, diagnose
from .crypto_policy import keygen
from .dashboard import serve_dashboard
from .git_change import git, source_head
from .github_remote import GithubCLI, RemoteEffects
from .guided import Guided
from .integration import Integration
from .launcher import Projects
from .model_jobs import JobEvent, ModelJobs
from .model_options import configure as configure_model
from .ollama_provider import CHAT, EMBED, embed_texts, embedding_identity
from .ollama_provider import request as ollama_request
from .release_policy import evaluate as evaluate_release
from .release_policy import revoke_signer
from .repository_index import Mode, source_snapshot
from .sensitive import SECRET
from .store import Event, Task, TaskStore, open_db, register, registered_root
from .workflow import ROLES, Workflow
from .workspace import Denied, exclusive, file_size, private_directory, project_directory

Reply: TypeAlias = Task | list[Event]
MAX_MESSAGE = 81920


def dispatch(store: TaskStore, request: object) -> Reply:
    if not isinstance(request, dict):
        raise Denied("invalid request")
    operation = request.get("op")
    if operation == "events":
        after = request.get("after")
        if type(after) is not int or not 0 <= after < 2**63:
            raise Denied("invalid event cursor")
        return store.events(after)
    task_id = request.get("id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", task_id):
        raise Denied("invalid operation key")
    match operation:
        case "submit":
            path = request.get("path")
            if not isinstance(path, str):
                raise Denied("invalid file path")
            return store.submit(task_id, path)
        case "show":
            return store.task(task_id)
        case "run":
            return store.run(task_id)
        case "approve" | "cancel":
            version = request.get("version")
            if type(version) is not int or not 1 <= version < 2**63:
                raise Denied("invalid task version")
            if operation == "approve":
                return store.approve(task_id, version)
            return store.cancel(task_id, version)
        case _:
            raise Denied("unknown operation")


ChangeReply: TypeAlias = ChangeView | list[ChangeEvent] | str


def field(request: dict[str, object], name: str, kind: type[str] | type[int]) -> str | int:
    value = request.get(name)
    if kind is str and isinstance(value, str):
        return value
    if kind is int and type(value) is int and 0 <= value < 2**63:
        return value
    raise Denied(f"invalid {name}")


async def dispatch_change(changes: LocalChanges, request: dict[str, object]) -> ChangeReply:
    operation = request.get("op")
    key = field(request, "id", str)
    assert isinstance(key, str)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key):
        raise Denied("invalid operation key")
    match operation:
        case "change-remediate":
            if request.get("query_osv") != 1:
                raise Denied(
                    "dependency repair requires authorization to send exact versions to OSV"
                )
            fix_branch = str(field(request, "branch", str))
            revision = source_head(changes.source, fix_branch)
            blob, lockfile = engineering.base_file(changes.source, revision, dependency.LOCKFILE)
            fix, fix_replacement = await asyncio.to_thread(
                dependency.candidate,
                changes.directory,
                str(field(request, "wheel", str)),
                str(field(request, "sha256", str)),
                lockfile,
            )
            if source_head(changes.source, fix_branch) != revision:
                raise Denied("source changed while preparing dependency remediation")
            return view(
                await changes.prepare(
                    key,
                    fix_branch,
                    dependency.LOCKFILE,
                    blob,
                    fix_replacement,
                    fix=fix,
                )
            )
        case "change-prepare":
            branch, path, expected, replacement = (
                field(request, name, str) for name in ("branch", "path", "expected", "replacement")
            )
            assert all(isinstance(value, str) for value in (branch, path, expected, replacement))
            return view(
                await changes.prepare(key, str(branch), str(path), str(expected), str(replacement))
            )
        case "change-diff":
            return changes.diff(key)
        case "change-show":
            return view(changes.get(key))
        case "change-events":
            return changes.history(key, int(field(request, "after", int)))
        case "change-validate":
            return view(await changes.validate(key))
        case "change-approve":
            return view(
                changes.approve(
                    key, int(field(request, "version", int)), str(field(request, "tree", str))
                )
            )
        case "change-cancel":
            return view(changes.cancel(key, int(field(request, "version", int))))
        case "change-commit":
            return view(
                changes.commit(
                    key, int(field(request, "version", int)), str(field(request, "message", str))
                )
            )
        case _:
            raise Denied("unknown local change operation")


async def dispatch_model(
    jobs: ModelJobs, request: dict[str, object]
) -> dict[str, object] | list[JobEvent]:
    key = str(field(request, "id", str))
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key):
        raise Denied("invalid operation key")
    match request.get("op"):
        case "model-submit":
            job = jobs.submit(
                key, str(field(request, "route", str)), str(field(request, "packet", str))
            )
        case "model-role-submit":
            job = engineering.submit_role(
                jobs,
                key,
                str(field(request, "role", str)),
                str(field(request, "packet", str)),
                str(request.get("memory", "")),
                model=str(request.get("model", "")),
                effort=str(request.get("effort", "")),
            )
        case "model-show":
            job = jobs.job(key)
        case "model-events":
            return jobs.history(key, int(field(request, "after", int)))
        case "model-approve":
            job = jobs.approve(
                key, int(field(request, "version", int)), str(field(request, "digest", str))
            )
        case "model-run":
            job = await jobs.run(key, int(field(request, "version", int)))
        case "model-cancel":
            job = jobs.cancel(key, int(field(request, "version", int)))
        case "model-accept":
            job = jobs.accept(
                key, int(field(request, "version", int)), str(field(request, "digest", str))
            )
        case _:
            raise Denied("unknown model operation")
    return jobs.view(job)


async def dispatch_index(workflow: Workflow, root_fd: int, request: dict[str, object]) -> object:
    index = workflow.index
    match request.get("op"):
        case "index-refresh":
            if workflow.active or workflow.refreshing:
                raise Denied("the project scheduler or index is busy")
            workflow.refreshing = True
            try:
                revision, files = await asyncio.to_thread(
                    source_snapshot, root_fd, str(field(request, "branch", str))
                )
                return index.rebuild(revision, files)
            finally:
                workflow.refreshing = False
        case "index-embed":
            lock = Path(f"/run/user/{os.getuid()}")
            private_directory(lock)
            with exclusive(lock / "agent-harness-ollama.lock"):
                model = await asyncio.to_thread(embedding_identity)
                batch = index.missing_vectors(model, 16)
                if not batch:
                    return {"model": model, "embedded": 0, "input_tokens": 0}
                vectors, tokens = await asyncio.to_thread(embed_texts, [text for _, text in batch])
                if await asyncio.to_thread(embedding_identity) != model:
                    raise Denied("embedding model changed during indexing")
                index.save_vectors(
                    model, list(zip([key for key, _ in batch], vectors, strict=True))
                )
                return {"model": model, "embedded": len(batch), "input_tokens": tokens}
        case "index-query":
            mode = str(field(request, "mode", str))
            if mode not in {"baseline", "lexical", "graph", "hybrid"}:
                raise Denied("unknown retrieval mode")
            query = str(field(request, "query", str))
            if len(query.encode()) > 512:
                raise Denied("retrieval query exceeds its byte budget")
            budget = int(field(request, "budget", int))
            semantic = None
            if mode == "hybrid":
                lock = Path(f"/run/user/{os.getuid()}")
                private_directory(lock)
                with exclusive(lock / "agent-harness-ollama.lock"):
                    model = await asyncio.to_thread(embedding_identity)
                    vectors, _ = await asyncio.to_thread(embed_texts, [query])
                    semantic = (model, vectors[0])
            return index.packet(query, cast(Mode, mode), budget, semantic)
        case _:
            raise Denied("unknown repository index operation")


async def dispatch_workflow(
    workflow: Workflow, integration: Integration, request: dict[str, object]
) -> object:
    operation = request.get("op")
    if operation == "workflow-roles":
        return {
            name: {
                "instruction": role.instruction,
                "operation": role.operation,
                "inputs": sorted(role.inputs),
                "outputs": sorted(role.outputs),
            }
            for name, role in ROLES.items()
        }
    key = str(field(request, "id", str))
    match operation:
        case "workflow-submit":
            return workflow.submit(key, str(field(request, "manifest", str)))
        case "workflow-show":
            return workflow.view(key)
        case "workflow-events":
            return workflow.history(key, int(field(request, "after", int)))
        case "workflow-approve":
            return workflow.approve(
                key, int(field(request, "version", int)), str(field(request, "digest", str))
            )
        case "workflow-run":
            return await workflow.run(key, int(field(request, "version", int)))
        case "workflow-pause":
            return workflow.request_pause(key, int(field(request, "version", int)))
        case "integrate-propose":
            return integration.propose(
                key, str(field(request, "workflow", str)), str(field(request, "branch", str))
            )
        case "integrate-show":
            return integration.view(key)
        case "integrate-validate":
            return await integration.validate(key)
        case "integrate-approve":
            return integration.approve(
                key, int(field(request, "version", int)), str(field(request, "digest", str))
            )
        case "integrate-apply":
            return integration.apply(
                key, int(field(request, "version", int)), str(field(request, "message", str))
            )
        case _:
            raise Denied("unknown workflow operation")


def dispatch_remote(remote: RemoteEffects, message: dict[str, object]) -> object:
    operation = message.get("op")
    if operation == "remote-issue":
        return remote.sync_issue(int(field(message, "number", int)))
    identifier = str(field(message, "id", str))
    match operation:
        case "remote-propose":
            checks = json.loads(str(field(message, "checks", str)))
            if not isinstance(checks, list) or not all(isinstance(check, str) for check in checks):
                raise Denied("invalid required check names")
            return remote.propose(
                identifier,
                str(field(message, "integration_id", str)),
                str(field(message, "branch", str)),
                str(field(message, "title", str)),
                checks,
            )
        case "remote-show":
            return remote.view(identifier)
        case "remote-approve":
            return remote.approve(
                identifier, int(field(message, "version", int)), str(field(message, "digest", str))
            )
        case "remote-publish":
            return remote.publish(identifier, int(field(message, "version", int)))
        case "remote-reconcile":
            return remote.reconcile(identifier)
        case "remote-ci":
            return remote.sync_ci(identifier)
        case _:
            raise Denied("unknown remote operation")


def dashboard_data(changes: LocalChanges, message: dict[str, object]) -> dict[str, object]:
    db = changes.db
    if message.get("op") == "dashboard-graph":
        after = int(field(message, "after", int)) if "after" in message else 0
        rows = db.execute(
            "SELECT i.rowid AS cursor,i.path AS source,MIN(s.path) AS target "
            "FROM repo_import i JOIN repo_source s ON i.module=s.module WHERE i.rowid>? "
            "GROUP BY i.rowid ORDER BY i.rowid LIMIT 101",
            (after,),
        ).fetchall()
        edges = [dict(row) for row in rows[:100]]
        return {
            "edges": edges,
            "cursor": rows[min(99, len(rows) - 1)]["cursor"] if rows else after,
            "more": len(rows) > 100,
        }
    rows = db.execute(
        "SELECT id,version,status,digest FROM workflow ORDER BY rowid DESC LIMIT 30"
    ).fetchall()
    usage = db.execute(
        "SELECT COUNT(*) AS attempts,COALESCE(SUM(charged),0) AS charged, "
        "COALESCE(SUM(CASE WHEN charged>0 AND (input IS NULL OR output IS NULL) THEN 1 ELSE 0 END),0) AS unknown "
        "FROM model_attempt"
    ).fetchone()
    by_role = db.execute(
        "SELECT COALESCE(r.role,'unassigned') AS role, j.route, COUNT(*) AS attempts, "
        "SUM(a.charged) AS charged, COALESCE(SUM(a.input),0) AS input, "
        "COALESCE(SUM(a.cached),0) AS cached, COALESCE(SUM(a.output),0) AS output, "
        "SUM(a.charged>0 AND (a.input IS NULL OR a.output IS NULL)) AS unknown FROM model_attempt a "
        "JOIN model_job j ON a.job=j.id LEFT JOIN role_request r ON a.job=r.job "
        "GROUP BY COALESCE(r.role,'unassigned'),j.route ORDER BY 1,2"
    ).fetchall()
    activity = db.execute(
        "SELECT workflow AS job,node,status,timestamp,NULL AS role FROM workflow_event UNION ALL "
        "SELECT e.job,NULL,e.status,e.timestamp,r.role FROM model_event e "
        "LEFT JOIN role_request r ON r.job=e.job ORDER BY timestamp DESC LIMIT 25"
    ).fetchall()
    resources = db.execute(
        "SELECT 'integration' AS operation,id,receipt FROM integration WHERE receipt IS NOT NULL "
        "ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if resources is None:
        resources = db.execute(
            "SELECT 'local change' AS operation,id,receipt FROM local_change WHERE receipt IS NOT NULL "
            "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    resource_view = None
    if resources is not None:
        receipt = json.loads(resources["receipt"])
        resource_view = {
            "operation": resources["operation"],
            "id": resources["id"],
            "peak_bytes": receipt.get("peak_bytes"),
            "cpu_ns": receipt.get("cpu_ns"),
        }
    index = db.execute("SELECT revision,overlay FROM repo_index_state").fetchone()
    project_roles = [
        dict(row) for row in db.execute("SELECT role,route,tokens FROM role_settings ORDER BY role")
    ]
    running = db.execute(
        "SELECT DISTINCT json_extract(n.value,'$.role') AS role FROM workflow w "
        "JOIN json_each(w.manifest,'$.nodes') n JOIN workflow_node s "
        "ON s.workflow=w.id AND s.id=json_extract(n.value,'$.id') WHERE s.status='running' "
        "UNION SELECT r.role FROM role_request r JOIN model_job j ON r.job=j.id "
        "WHERE j.status IN ('running','cancelling')"
    ).fetchall()
    security = []
    for report in db.execute(
        "SELECT integration,commit_oid,report FROM release_report ORDER BY rowid DESC LIMIT 5"
    ):
        result = json.loads(report["report"])
        security.append(
            {
                "integration": report["integration"],
                "commit": report["commit_oid"],
                "ready_at_assessment": result["release_ready"],
                "count": len(result["findings"]),
                "rules": sorted({item["rule"] for item in result["findings"]})[:20],
            }
        )
    history = []
    try:
        raw = git("-C", str(changes.source), "log", "-20", "--format=%H%x00%s", "--")
    except Denied:
        raw = b""
    for line in raw.splitlines():
        commit, sep, subject = line.partition(b"\0")
        if sep:
            history.append(
                {
                    "commit": commit.decode("ascii", "replace"),
                    "subject": "[redacted]"
                    if SECRET.search(subject)
                    else subject.decode("utf-8", "replace")[:240],
                }
            )
    return {
        "workflows": [dict(row) for row in rows],
        "usage": dict(usage),
        "history": history,
        "by_role": [dict(row) for row in by_role],
        "activity": [dict(row) for row in activity],
        "security": security,
        "resources": resource_view,
        "index": dict(index) if index else None,
        "model_settings": project_roles,
        "active_roles": [row[0] for row in running],
    }


async def handle(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    store: TaskStore,
    changes: LocalChanges,
    models: ModelJobs,
    workflow: Workflow,
    integration: Integration,
    remote: RemoteEffects,
) -> None:
    response: dict[str, object]
    try:
        try:
            async with asyncio.timeout(5):
                raw = await reader.readline()
            request = json.loads(raw)
            operation = request.get("op") if isinstance(request, dict) else None
            if isinstance(operation, str) and operation.startswith("change-"):
                response = {"result": await dispatch_change(changes, request)}
            elif isinstance(operation, str) and operation.startswith("model-"):
                response = {"result": await dispatch_model(models, request)}
            elif operation == "role-configure":
                response = {
                    "result": engineering.configure(
                        models,
                        str(field(request, "role", str)),
                        str(field(request, "route", str)),
                        int(field(request, "tokens", int)),
                    )
                }
            elif operation == "role-model":
                role = str(field(request, "role", str))
                if role not in ROLES and role != "project":
                    raise Denied("Unknown model configuration scope")
                config = {
                    name: field(request, name, kind)
                    for name, kind in (
                        ("model", str),
                        ("effort", str),
                        ("context_bytes", int),
                        ("output_bytes", int),
                        ("timeout", int),
                        ("attempts", int),
                    )
                    if name in request
                }
                response = {"result": configure_model(models.db, role, config)}
            elif operation in {"role-memory-show", "role-memory-set"}:
                response = {
                    "result": engineering.memory(
                        models,
                        str(field(request, "role", str)),
                        str(field(request, "id", str)),
                        str(field(request, "text", str))
                        if operation == "role-memory-set"
                        else None,
                    )
                }
            elif operation == "engineering-triage":
                response = {
                    "result": models.view(
                        engineering.triage(
                            models, str(field(request, "id", str)), str(field(request, "goal", str))
                        )
                    )
                }
            elif operation in {"engineering-propose", "work-propose"}:
                guided = operation == "work-propose"
                options = engineering.Routing(
                    mode=str(request.get("execution", "auto")),
                    selection=str(request.get("selection", "automatic")),
                    indexing=str(request.get("indexing", "auto")),
                    roles=tuple(filter(None, str(request.get("agents", "")).split(","))),
                    paths=engineering.target_fields(str(field(request, "paths", str)))
                    if "paths" in request
                    else (),
                    task_tokens=int(field(request, "task_tokens", int))
                    if "task_tokens" in request
                    else 0,
                    workflow_tokens=int(field(request, "workflow_tokens", int))
                    if "workflow_tokens" in request
                    else 0,
                    triage=str(request.get("triage", "")),
                    escalate=str(request.get("escalate", "")),
                    guided=guided,
                    model=str(request.get("model", "")),
                    effort=str(request.get("effort", "")),
                    task_limit=int(field(request, "task_limit", int))
                    if "task_limit" in request
                    else engineering.MAX_HIERARCHY_TASKS,
                )
                branch = str(request.get("branch", "")).strip()
                if guided and not branch:
                    branch = (
                        git(
                            "--git-dir",
                            str(changes.source / ".git"),
                            "symbolic-ref",
                            "--short",
                            "HEAD",
                        )
                        .decode()
                        .strip()
                    )
                goal = str(field(request, "goal", str)).strip()
                mode, _ = engineering.classify(goal, options)
                if options.indexing == "full" or (
                    options.indexing == "auto"
                    and (mode != "fast" or bool(options.triage))
                    and not options.paths
                    and changes.db.execute("SELECT 1 FROM repo_index_state").fetchone() is not None
                ):
                    await dispatch_index(
                        workflow, store.root_fd, {"op": "index-refresh", "branch": branch}
                    )
                job = engineering.propose(
                    models,
                    workflow,
                    str(field(request, "id", str))
                    if "id" in request or not guided
                    else uuid4().hex[:16],
                    branch,
                    goal,
                    str(request.get("memory", "")),
                    options,
                )
                response = {
                    "result": Guided(models, workflow, integration).view(job.id)
                    if guided
                    else models.view(job)
                }
            elif operation in {
                "work-show",
                "work-list",
                "work-send",
                "work-build",
                "work-validate",
                "work-integrate",
                "work-replan",
                "work-repair",
            }:
                session = Guided(models, workflow, integration)
                if operation == "work-list":
                    response = {"result": session.list()}
                else:
                    identifier = str(field(request, "id", str))
                    response = {
                        "result": session.view(identifier)
                        if operation == "work-show"
                        else await session.act(
                            operation,
                            identifier,
                            int(field(request, "version", int)) if "version" in request else 0,
                            str(field(request, "digest", str)) if "digest" in request else "",
                        )
                    }
            elif operation == "engineering-draft":
                response = {
                    "result": engineering.compile_plan(
                        models,
                        workflow,
                        str(field(request, "id", str)),
                        str(field(request, "plan", str)),
                    )
                }
            elif isinstance(operation, str) and operation.startswith("index-"):
                response = {"result": await dispatch_index(workflow, store.root_fd, request)}
            elif isinstance(operation, str) and operation.startswith(("workflow-", "integrate-")):
                response = {"result": await dispatch_workflow(workflow, integration, request)}
            elif isinstance(operation, str) and operation.startswith("remote-"):
                response = {"result": dispatch_remote(remote, request)}
            elif operation in {"dashboard-overview", "dashboard-graph"}:
                response = {"result": dashboard_data(changes, request)}
            elif operation == "project-info":
                project = registered_root(changes.db)
                try:
                    branch = (
                        git(
                            "--git-dir",
                            str(changes.source / ".git"),
                            "symbolic-ref",
                            "--short",
                            "HEAD",
                        )
                        .decode()
                        .strip()
                    )
                except Denied:
                    branch = None
                response = {
                    "result": {
                        "repository": str(project[0]) if project else None,
                        "branch": branch,
                        "codex": models.config is not None,
                    }
                }
            elif operation == "release-check":
                signing_key = (
                    Path(str(field(request, "signing_key", str)))
                    if "signing_key" in request
                    else None
                )
                response = {
                    "result": evaluate_release(
                        integration,
                        str(field(request, "id", str)),
                        query_osv=request.get("query_osv") == 1,
                        signing_key=signing_key,
                    )
                }
            elif operation == "crypto-revoke-signer":
                response = {
                    "result": {
                        "revoked": revoke_signer(
                            changes.db, Path(str(field(request, "recipient", str)))
                        )
                    }
                }
            elif operation == "crypto-revoke":
                response = {
                    "result": {
                        "revoked": revoke_recipient(
                            changes.db, Path(str(field(request, "recipient", str)))
                        )
                    }
                }
            elif operation == "backup-create":
                response = {
                    "result": create_backup(
                        changes.db,
                        changes.directory,
                        changes.source,
                        Path(str(field(request, "output", str))),
                        Path(str(field(request, "recipient", str))),
                        str(field(request, "legacy", str)) if "legacy" in request else None,
                    )
                }
            else:
                response = {"result": dispatch(store, request)}
        except Denied as error:
            response = {"error": str(error)}
        except (TimeoutError, ValueError, RecursionError):
            response = {"error": "invalid request"}
        except sqlite3.Error as error:
            print(f"state operation failed ({error.__class__.__name__})", file=sys.stderr)
            response = {"error": "state operation failed"}
        writer.write(json.dumps(response).encode() + b"\n")
        async with asyncio.timeout(5):
            await writer.drain()
    except (ConnectionError, TimeoutError):
        pass
    finally:
        writer.close()


async def serve(
    directory: Path, provider_config: CodexConfig | None = None, github: GithubCLI | None = None
) -> None:
    private_directory(directory)
    with exclusive(directory / "coordinator.lock"), closing(open_db(directory)) as db:
        project = registered_root(db)
        if project is None:
            raise Denied("project registration incomplete")
        root, device, inode = project
        root_fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(root_fd)
            if (info.st_dev, info.st_ino) != (device, inode):
                raise Denied("registered root identity changed")
            store = TaskStore(db, root_fd)
            store.recover()
            changes = LocalChanges(db, directory, root_fd)
            changes.recover()
            models = ModelJobs(db, directory, provider_config)
            models.recover()
            workflow = Workflow(db, changes, models)
            workflow.recover()
            integration = Integration(db, changes, workflow)
            integration.recover()
            remote = RemoteEffects(db, integration, github)
            try:
                await listen(directory, store, changes, models, workflow, integration, remote)
            finally:
                await workflow.stop_background()
        finally:
            os.close(root_fd)


async def listen(
    directory: Path,
    store: TaskStore,
    changes: LocalChanges,
    models: ModelJobs,
    workflow: Workflow,
    integration: Integration,
    remote: RemoteEffects,
) -> None:
    socket_path = directory / "control.sock"
    socket_path.unlink(missing_ok=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        server = await asyncio.start_unix_server(
            lambda reader, writer: handle(
                reader, writer, store, changes, models, workflow, integration, remote
            ),
            path=socket_path,
            limit=MAX_MESSAGE,
        )
        async with server:
            socket_path.chmod(0o600)
            print("ready", flush=True)
            await stop.wait()
    finally:
        socket_path.unlink(missing_ok=True)


async def request(directory: Path, payload: dict[str, str | int]) -> object:
    private_directory(directory)
    async with asyncio.timeout(135):
        reader, writer = await asyncio.open_unix_connection(
            directory / "control.sock", limit=1 << 20
        )
        try:
            writer.write(json.dumps(payload).encode() + b"\n")
            await writer.drain()
            response = json.loads(await reader.readline())
            if "error" in response:
                raise Denied(response["error"])
            return response["result"]
        finally:
            writer.close()
            await writer.wait_closed()


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--state", type=Path, default=Path.home() / ".agent-harness")
    cli.add_argument("--project")
    cli.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    commands = cli.add_subparsers(dest="command", required=True)
    diagnostics = commands.add_parser("doctor")
    diagnostics.add_argument("--codex-bin", type=Path)
    diagnostics.add_argument("--codex-auth-file", type=Path)
    dashboard = commands.add_parser("dashboard")
    dashboard.add_argument("--port", type=int, default=0)
    dashboard.add_argument("--launch-file", type=Path, required=True)
    start = commands.add_parser("start", help="open the local project workspace")
    start.add_argument("--port", type=int, default=0)
    start.add_argument("--launch-file", type=Path)
    work = commands.add_parser("work", help="walk through a reviewed engineering request")
    work.add_argument("goal", nargs="?")
    work.add_argument("--resume")
    work.add_argument("--branch", default="")
    work.add_argument("--paths", default="")
    work.add_argument("--execution", choices=("auto", "fast", "standard", "full"), default="auto")
    work.add_argument("--model", default="")
    work.add_argument("--effort", default="")
    work.add_argument("--task-limit", type=int)
    work.add_argument("--workflow-tokens", type=int)
    commands.add_parser("register").add_argument("root", type=Path)
    commands.add_parser("init-project").add_argument("root", type=Path)
    server = commands.add_parser("serve")
    server.add_argument("--codex-bin", type=Path)
    server.add_argument("--codex-auth-file", type=Path)
    server.add_argument("--offline", action="store_true")
    server.add_argument(
        "--auto-codex", action="store_true", help="discover a local Codex installation"
    )
    server.add_argument("--github")
    commands.add_parser("events").add_argument("--after", type=int, default=0)
    for name in ("submit", "show", "approve", "run", "cancel"):
        command = commands.add_parser(name)
        command.add_argument("id")
        if name == "submit":
            command.add_argument("path")
        if name in {"approve", "cancel"}:
            command.add_argument("version", type=int)
    prepare = commands.add_parser("change-prepare")
    prepare.add_argument("id")
    prepare.add_argument("branch")
    prepare.add_argument("path")
    prepare.add_argument("expected")
    prepare.add_argument("replacement_file", type=Path)
    for name in ("show", "diff", "events", "validate", "approve", "cancel", "commit"):
        command = commands.add_parser(f"change-{name}")
        command.add_argument("id")
        if name == "events":
            command.add_argument("--after", type=int, default=0)
        if name in {"approve", "cancel", "commit"}:
            command.add_argument("version", type=int)
        if name == "approve":
            command.add_argument("tree")
        if name == "commit":
            command.add_argument("message")
    submit_model = commands.add_parser("model-submit")
    submit_model.add_argument("id")
    submit_model.add_argument("route", choices=("codex", "ollama"))
    submit_model.add_argument("packet_file", type=Path)
    role_model = commands.add_parser("model-role-submit")
    role_model.add_argument("id")
    role_model.add_argument("role", choices=tuple(ROLES))
    role_model.add_argument("packet_file", type=Path)
    role_model.add_argument("--memory", default="")
    role_model.add_argument("--model", default="")
    role_model.add_argument("--effort", default="")
    profile = commands.add_parser("role-model")
    profile.add_argument("role", choices=("project", *ROLES))
    profile.add_argument("--model")
    profile.add_argument("--effort")
    for name in ("context-bytes", "output-bytes", "timeout", "attempts"):
        profile.add_argument(f"--{name}", type=int)
    repair = commands.add_parser("change-remediate")
    repair.add_argument("id")
    repair.add_argument("branch")
    repair.add_argument("wheel")
    repair.add_argument("sha256")
    repair.add_argument("--query-osv", action="store_true", required=True)
    setting = commands.add_parser("role-configure")
    setting.add_argument("role", choices=("project", *ROLES))
    setting.add_argument("route", choices=("codex", "ollama"))
    setting.add_argument("tokens", type=int)
    for memory_command in ("role-memory-show", "role-memory-set"):
        memory = commands.add_parser(memory_command)
        memory.add_argument("role", choices=tuple(ROLES))
        memory.add_argument("id")
        if memory_command == "role-memory-set":
            memory.add_argument("text")
    goal = commands.add_parser("engineering-propose")
    goal.add_argument("id")
    goal.add_argument("branch")
    goal.add_argument("goal")
    goal.add_argument("--memory", default="")
    goal.add_argument("--model", default="")
    goal.add_argument("--effort", default="")
    goal.add_argument("--execution", choices=("auto", "fast", "standard", "full"), default="auto")
    goal.add_argument("--selection", choices=("automatic", "review", "manual"), default="automatic")
    goal.add_argument("--indexing", choices=("auto", "full", "skip"), default="auto")
    goal.add_argument("--agents", default="", help="comma-separated eligible edit roles")
    goal.add_argument("--paths", default="", help="comma-separated repository-relative paths")
    goal.add_argument("--task-tokens", type=int, default=0)
    goal.add_argument("--workflow-tokens", type=int, default=0)
    goal.add_argument("--triage", default="", help="completed same-goal local routing request")
    goal.add_argument("--escalate", default="", help="previous same-goal Fast proposal")
    triage = commands.add_parser("engineering-triage")
    triage.add_argument("id")
    triage.add_argument("goal")
    draft = commands.add_parser("engineering-draft")
    draft.add_argument("id")
    draft.add_argument("plan")
    for name in ("show", "events", "approve", "run", "cancel", "accept"):
        command = commands.add_parser(f"model-{name}")
        command.add_argument("id")
        if name == "events":
            command.add_argument("--after", type=int, default=0)
        if name in {"approve", "run", "cancel", "accept"}:
            command.add_argument("version", type=int)
        if name in {"approve", "accept"}:
            command.add_argument("digest")
    commands.add_parser("index-refresh").add_argument("branch")
    commands.add_parser("index-embed")
    query = commands.add_parser("index-query")
    query.add_argument("mode", choices=("baseline", "lexical", "graph", "hybrid"))
    query.add_argument("query")
    query.add_argument("--budget", type=int, default=4096)
    commands.add_parser("workflow-roles")
    for name in ("submit", "show", "events", "approve", "run", "pause"):
        command = commands.add_parser(f"workflow-{name}")
        command.add_argument("id")
        if name == "submit":
            command.add_argument("manifest_file", type=Path)
        if name == "events":
            command.add_argument("--after", type=int, default=0)
        if name in {"approve", "run", "pause"}:
            command.add_argument("version", type=int)
        if name == "approve":
            command.add_argument("digest")
    for name in ("propose", "show", "validate", "approve", "apply"):
        command = commands.add_parser(f"integrate-{name}")
        command.add_argument("id")
        if name == "propose":
            command.add_argument("workflow")
            command.add_argument("branch")
        if name in {"approve", "apply"}:
            command.add_argument("version", type=int)
            command.add_argument("digest" if name == "approve" else "message")
    backup = commands.add_parser("backup-create")
    backup.add_argument("output", type=Path)
    backup.add_argument("recipient", type=Path)
    backup.add_argument("--authorize-legacy-rsa", dest="legacy")
    commands.add_parser("crypto-keygen").add_argument("key_directory", type=Path)
    commands.add_parser("crypto-revoke").add_argument("recipient", type=Path)
    commands.add_parser("crypto-revoke-signer").add_argument("recipient", type=Path)
    restore = commands.add_parser("backup-restore")
    restore.add_argument("archive", type=Path)
    restore.add_argument("keyfile", type=Path)
    restore.add_argument("destination", type=Path)
    restore.add_argument("--authorize-legacy-rsa", dest="legacy")
    release = commands.add_parser("release-check")
    release.add_argument("id")
    release.add_argument("--signing-key", type=Path)
    release.add_argument("--query-osv", action="store_true")
    commands.add_parser("remote-issue").add_argument("number", type=int)
    for name in ("propose", "show", "approve", "publish", "reconcile", "ci"):
        command = commands.add_parser(f"remote-{name}")
        command.add_argument("id")
        if name == "propose":
            command.add_argument("integration_id")
            command.add_argument("branch")
            command.add_argument("title")
            command.add_argument("checks", nargs="+")
        if name in {"approve", "publish"}:
            command.add_argument("version", type=int)
        if name == "approve":
            command.add_argument("digest")
    return cli


def doctor(
    state: Path, executable: Path | None = None, auth: Path | None = None
) -> dict[str, object]:
    if state.exists():
        private_directory(state)
    directory = Path(__file__).resolve().parent
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        file_size(fd, Path(__file__).name)
    finally:
        os.close(fd)
    with socket.socket(socket.AF_UNIX):
        pass
    try:
        provider = asyncio.run(diagnose(CodexConfig.discover(executable, auth)))
    except (Denied, OSError, TimeoutError) as error:
        provider = {
            "status": "unavailable",
            "error": str(error)
            if isinstance(error, Denied)
            else "Codex sandbox startup did not complete; check Bubblewrap and installation",
        }
    try:
        # Optional provider health checks must not wait for an inference deadline.
        models = ollama_request("tags", timeout=2).get("models", [])
        names = [entry.get("name") for entry in models if isinstance(entry, dict)]
        local = {
            "status": "reachable",
            "supported_models": [name for name in (CHAT, EMBED) if name in names],
        }
    except Denied:
        local = {"status": "unavailable", "error": "Start Ollama on loopback to use local models"}
    return {
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "openat2": True,
        "unix_socket": True,
        "state": str(state),
        "state_exists": state.exists(),
        "max_project_name_fits_socket": len(os.fsencode(state / ("p" * 32) / "control.sock"))
        <= 107,
        "codex": provider,
        "ollama": local,
    }


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        if args.command == "doctor":
            from .terminal import show_diagnostics

            if args.project is not None:
                raise Denied("doctor takes no project")
            show_diagnostics(
                doctor(args.state.absolute(), args.codex_bin, args.codex_auth_file),
                machine=args.json or not sys.stdout.isatty(),
            )
            return 0
        if args.command in {"dashboard", "start"}:
            if (
                args.command == "dashboard" and args.project is not None
            ) or not 0 <= args.port <= 65535:
                raise Denied("dashboard binds only to an IPv4 loopback port")

            def call(directory: Path, payload: dict[str, str | int]) -> object:
                return asyncio.run(request(directory, payload))

            state = args.state.absolute()
            manager = None
            if args.command == "start":
                private_directory(state, create=True)
                manager = Projects(state)
                if args.project:
                    manager.manage(args.project, {"op": "project-open"})
            file = args.launch_file or state / f"dashboard-{uuid4().hex[:8]}.link"
            old_signal = signal.signal(signal.SIGTERM, signal.default_int_handler)
            try:
                serve_dashboard(
                    state, call, args.port, file.absolute(), manager.manage if manager else None
                )
            finally:
                signal.signal(signal.SIGTERM, old_signal)
                if manager:
                    manager.close()
            return 0
        if args.project is None:
            raise Denied("--project is required")
        state = args.state.absolute()
        directory = project_directory(state, args.project)
        if len(os.fsencode(directory / "control.sock")) > 107:
            raise Denied("state path is too long for the Unix socket")
        if args.command == "crypto-keygen":
            print(json.dumps({"recipient": keygen(args.key_directory)}))
            return 0
        if args.command == "backup-restore":
            print(
                json.dumps(
                    restore_backup(
                        state,
                        args.project,
                        args.archive,
                        args.keyfile,
                        args.destination,
                        args.legacy,
                    )
                )
            )
            return 0
        private_directory(state, create=args.command in {"register", "init-project"})
        if args.command in {"register", "init-project"}:
            register(
                state,
                args.project,
                args.root,
                initialize=engineering.initialize if args.command == "init-project" else None,
            )
        elif args.command == "serve":
            provider = None
            if args.offline and (args.auto_codex or args.codex_bin or args.codex_auth_file):
                raise Denied("Choose an offline coordinator or a Codex configuration")
            if args.auto_codex or args.codex_bin or args.codex_auth_file:
                try:
                    provider = CodexConfig.discover(args.codex_bin, args.codex_auth_file)
                except Denied as error:
                    if args.codex_bin is not None or args.codex_auth_file is not None:
                        raise
                    print(f"Cloud provider unavailable: {error}", file=sys.stderr)
            github = GithubCLI(args.github) if args.github else None
            asyncio.run(serve(directory, provider, github))
        elif args.command == "work":
            from .terminal import guided_work

            if bool(args.goal) == bool(args.resume):
                raise Denied("Provide a request description or --resume REQUEST")
            initial = (
                {"op": "work-show", "id": args.resume}
                if args.resume
                else {
                    "op": "work-propose",
                    "goal": args.goal,
                    "execution": args.execution,
                    "branch": args.branch,
                    "paths": args.paths,
                    "model": args.model,
                    "effort": args.effort,
                }
            )
            if not args.resume:
                for option in ("task_limit", "workflow_tokens"):
                    if (value := getattr(args, option)) is not None:
                        initial[option] = value
            try:
                asyncio.run(
                    guided_work(
                        lambda payload: request(directory, payload),
                        initial,
                        args.project,
                        interactive=sys.stdout.isatty() and sys.stdin.isatty() and not args.json,
                    )
                )
            except KeyboardInterrupt:
                print(
                    "Interrupted. Reopen the request under Recent requests to check its saved stage.",
                    file=sys.stderr,
                )
                return 130
        else:
            payload: dict[str, str | int] = {"op": args.command}
            for key in (
                "id",
                "path",
                "version",
                "after",
                "branch",
                "expected",
                "tree",
                "message",
                "route",
                "digest",
                "mode",
                "query",
                "budget",
                "workflow",
                "title",
                "number",
                "integration_id",
                "role",
                "tokens",
                "goal",
                "memory",
                "text",
                "plan",
                "execution",
                "selection",
                "indexing",
                "agents",
                "paths",
                "task_tokens",
                "workflow_tokens",
                "wheel",
                "sha256",
                "triage",
                "escalate",
                "model",
                "effort",
                "context_bytes",
                "output_bytes",
                "timeout",
                "attempts",
            ):
                if getattr(args, key, None) is not None:
                    payload[key] = getattr(args, key)
            if args.command == "change-prepare":
                with args.replacement_file.open("rb") as stream:
                    data = stream.read(4097)
                if len(data) > 4096:
                    raise Denied("replacement exceeds 4096 bytes")
                payload["replacement"] = data.decode("utf-8")
            if args.command in {"model-submit", "model-role-submit"}:
                with args.packet_file.open("rb") as stream:
                    data = stream.read(2049)
                if len(data) > 2048:
                    raise Denied("model packet exceeds 2048 bytes")
                payload["packet"] = data.decode("utf-8")
            if args.command == "release-check":
                if args.signing_key is not None:
                    payload["signing_key"] = str(args.signing_key.absolute())
                if args.query_osv:
                    payload["query_osv"] = 1
            if args.command == "change-remediate" and args.query_osv:
                payload["query_osv"] = 1
            if args.command == "remote-propose":
                payload["checks"] = json.dumps(args.checks)
            if args.command == "backup-create":
                payload["output"] = str(args.output.absolute())
                if args.legacy is not None:
                    payload["legacy"] = args.legacy
            if args.command in {"backup-create", "crypto-revoke", "crypto-revoke-signer"}:
                payload["recipient"] = str(args.recipient.absolute())
            if args.command == "workflow-submit":
                with args.manifest_file.open("rb") as stream:
                    data = stream.read(12_289)
                if len(data) > 12_288:
                    raise Denied("workflow manifest exceeds 12,288 bytes")
                payload["manifest"] = data.decode("utf-8")
            print(json.dumps(asyncio.run(request(directory, payload))))
        return 0
    except (OSError, Denied, sqlite3.Error, TimeoutError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
