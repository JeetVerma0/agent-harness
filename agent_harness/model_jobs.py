"""Approved model requests, durable attempts and budget reconciliation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from .codex_provider import (
    MODEL,
    TURN_BUDGET,
    CloudResult,
    CodexConfig,
    ProviderStopped,
    Usage,
    codex,
)
from .model_options import Generation, validate
from .ollama_provider import CHAT, EMBED, local_route, local_summary
from .sensitive import SECRET
from .store import APPROVAL_SECONDS
from .workspace import Denied, exclusive, private_directory

POLICY = 1
LOCAL_BUDGET = 5_000
MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class Job:
    id: str
    version: int
    status: str
    route: str
    packet: str
    digest: str
    expires: int | None
    approval_policy: int | None
    result: str | None
    error: str | None


class Attempt(TypedDict):
    number: int
    charged: int
    thread: str | None
    turn: str | None
    input: int | None
    cached: int | None
    output: int | None
    latency_ms: int | None


class JobEvent(TypedDict):
    seq: int
    version: int
    status: str
    timestamp: int


@dataclass(frozen=True)
class RoleRequest:
    role: str
    tokens: int
    scope: str = ""


def identity(route: str, packet: str, role: RoleRequest | None = None) -> str:
    fields: list[object] = [POLICY, route, MODEL if route == "codex" else [CHAT, EMBED], packet]
    if role is not None:
        fields.extend((role.role, role.tokens, role.scope))
    binding = json.dumps(fields)
    return hashlib.sha256(binding.encode()).hexdigest()


def scan(text: str) -> None:
    if SECRET.search(text.encode()):
        raise Denied("model exchange contains a likely credential")


class ModelJobs:
    def __init__(self, db: sqlite3.Connection, directory: Path, config: CodexConfig | None) -> None:
        self.db = db
        self.directory = directory
        self.config = config
        self.active: dict[str, asyncio.Event] = {}

    def job(self, key: str) -> Job:
        row = self.db.execute("SELECT * FROM model_job WHERE id = ?", (key,)).fetchone()
        if row is None:
            raise Denied("model request does not exist in this project")
        return Job(**dict(row))

    def attempts(self, key: str) -> list[Attempt]:
        rows = self.db.execute(
            "SELECT number, charged, thread, turn, input, cached, output, latency_ms "
            "FROM model_attempt WHERE job = ? ORDER BY number",
            (key,),
        )
        return [cast(Attempt, dict(row)) for row in rows]

    def view(self, job: Job) -> dict[str, object]:
        role = self.role(job.id)
        result = json.loads(job.result) if job.result else None
        if isinstance(result, dict) and "embedding" in result:
            result["embedding_dimensions"] = len(result.pop("embedding"))
        generation = self.generation(job.id)
        confirmation = self.db.execute(
            "SELECT provider_config FROM model_attempt WHERE job=? ORDER BY number DESC LIMIT 1",
            (job.id,),
        ).fetchone()
        return {
            "id": job.id,
            "version": job.version,
            "status": job.status,
            "route": job.route,
            "model": json.loads(confirmation[0])
            if confirmation and confirmation[0]
            else {
                "requested": generation.model if job.route == "codex" else CHAT,
                "effort_requested": generation.effort or None,
                "resolved": None,
                "confirmed": False,
            },
            "role": role.role if role else None,
            "token_budget": role.tokens if role else None,
            "routing": json.loads(role.scope) if role and role.scope else None,
            "packet": job.packet,
            "digest": job.digest,
            "result": result,
            "error": job.error,
            "attempts": self.attempts(job.id),
            "result_digest": hashlib.sha256(job.result.encode()).hexdigest()
            if job.result
            else None,
        }

    def history(self, key: str, after: int) -> list[JobEvent]:
        self.job(key)
        rows = self.db.execute(
            "SELECT seq, version, status, timestamp FROM model_event "
            "WHERE job = ? AND seq > ? ORDER BY seq LIMIT 100",
            (key, after),
        )
        return [cast(JobEvent, dict(row)) for row in rows]

    def event(self, key: str, version: int, status: str) -> None:
        self.db.execute(
            "INSERT INTO model_event(job, version, status, timestamp) VALUES (?, ?, ?, ?)",
            (key, version, status, time.time_ns()),
        )

    def update(self, job: Job, status: str, **values: int | str | None) -> None:
        expressions = "".join(f", {key} = ?" for key in values)
        result = self.db.execute(
            f"UPDATE model_job SET version = version + 1, status = ?{expressions} "
            "WHERE id = ? AND version = ?",
            (status, *values.values(), job.id, job.version),
        )
        if result.rowcount != 1:
            raise Denied("stale model request version")
        self.event(job.id, job.version + 1, status)

    def role(self, key: str) -> RoleRequest | None:
        row = self.db.execute(
            "SELECT role,tokens,scope FROM role_request WHERE job=?", (key,)
        ).fetchone()
        return RoleRequest(*row) if row is not None else None

    def generation(self, key: str) -> Generation:
        role = self.role(key)
        scope = json.loads(role.scope) if role and role.scope else None
        options = scope.get("generation") if isinstance(scope, dict) else None
        return validate(Generation(**options)) if isinstance(options, dict) else Generation()

    def submit(self, key: str, route: str, packet: str, role: RoleRequest | None = None) -> Job:
        if (
            route not in {"codex", "ollama"}
            or not 12 <= len(packet.encode()) <= 2048
            or "\0" in packet
        ):
            raise Denied("invalid model route or packet length")
        scan(packet)
        digest = identity(route, packet, role)
        with self.db:
            inserted = self.db.execute(
                "INSERT INTO model_job(id, version, status, route, packet, digest) "
                "VALUES (?, 1, 'proposed', ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (key, route, packet, digest),
            )
            if inserted.rowcount:
                if role is not None:
                    self.db.execute(
                        "INSERT INTO role_request VALUES(?,?,?,?)",
                        (key, role.role, role.tokens, role.scope),
                    )
                self.event(key, 1, "proposed")
            job = self.job(key)
            if job.digest != digest:
                raise Denied("operation key already belongs to a different model request")
        return job

    def require_envelope(self, key: str, envelope: str | None) -> None:
        role = self.role(key)
        scope = json.loads(role.scope) if role and role.scope else None
        if isinstance(scope, dict) and scope.get("parent"):
            row = self.db.execute(
                "SELECT digest,status FROM workflow WHERE id=?", (scope["parent"],)
            ).fetchone()
            if (
                not envelope
                or scope.get("envelope") != envelope
                or row is None
                or tuple(row) != (envelope, "running")
            ):
                raise Denied("Model task requires the current reviewed workflow envelope")

    def approve(self, key: str, version: int, digest: str, *, envelope: str | None = None) -> Job:
        self.require_envelope(key, envelope)
        job = self.job(key)
        if (
            job.version != version
            or job.digest != digest
            or job.digest != identity(job.route, job.packet, self.role(key))
            or job.status not in {"proposed", "paused", "cancelled", "approved"}
        ):
            raise Denied("stale model approval or packet")
        if len(self.attempts(key)) >= self.generation(key).attempts:
            raise Denied("model request has exhausted its attempt budget")
        if job.route == "codex" and self.config is None:
            raise Denied("Codex is not configured for this coordinator")
        scan(job.packet)
        with self.db:
            self.update(
                job,
                "approved",
                expires=int(time.time()) + APPROVAL_SECONDS,
                approval_policy=POLICY,
                error=None,
            )
        return self.job(key)

    async def run(self, key: str, version: int, *, envelope: str | None = None) -> Job:
        self.require_envelope(key, envelope)
        job = self.job(key)
        role = self.role(key)
        if job.status in {"completed", "accepted"}:
            return job
        if (
            job.version != version
            or job.status != "approved"
            or (job.expires or 0) <= int(time.time())
            or job.approval_policy != POLICY
            or job.digest != identity(job.route, job.packet, role)
        ):
            raise Denied("current model packet approval required")
        scan(job.packet)
        history = self.attempts(key)
        if len(history) >= self.generation(key).attempts:
            raise Denied("model request has exhausted its attempt budget")
        reserve = TURN_BUDGET if job.route == "codex" else LOCAL_BUDGET
        budget = role.tokens if role is not None else MAX_ATTEMPTS * reserve
        if sum(previous["charged"] for previous in history) + reserve > budget:
            raise Denied("model request has exhausted its token budget")
        lock_dir = Path(f"/run/user/{os.getuid()}")
        private_directory(lock_dir)
        with exclusive(lock_dir / f"agent-harness-{job.route}.lock"):
            stop = asyncio.Event()
            self.active[key] = stop
            number = len(history) + 1
            thread = history[-1]["thread"] if history else None
            try:
                with self.db:
                    self.update(job, "running", expires=None)
                    self.db.execute(
                        "INSERT INTO model_attempt(job, number, charged, thread) VALUES (?, ?, ?, ?)",
                        (key, number, reserve, thread),
                    )
                job = self.job(key)
                return await self.execute(job, number, thread, stop, reserve)
            finally:
                self.active.pop(key, None)

    async def execute(
        self, job: Job, number: int, thread: str | None, stop: asyncio.Event, reserve: int
    ) -> Job:
        started = time.monotonic_ns()
        model_result: object = None
        used_input = cached = used_output = None
        error = None
        undelivered = False
        local_confirmation = None
        try:
            if job.route == "codex":
                cloud = await self.cloud(job, number, thread, stop)
                model_result = cloud["plan"]
                usage = cloud["usage"]
                if usage is not None:
                    used_input, cached, used_output = (
                        usage["input"],
                        usage["cached"],
                        usage["output"],
                    )
            else:
                role = self.role(job.id)
                if role and role.role == "orchestrator" and role.scope:
                    advice = await asyncio.to_thread(local_route, job.packet)
                    used_input, used_output = advice["input"], advice["output"]
                    model_result = advice
                else:
                    local = await asyncio.to_thread(local_summary, job.packet)
                    used_input, used_output = local["input"], local["output"]
                    model_result = local
                local_confirmation = json.dumps(
                    {"requested": CHAT, "resolved": CHAT, "confirmed": True}
                )
            scan(json.dumps(model_result))
            if (
                used_input is not None
                and used_output is not None
                and used_input + used_output > reserve
            ):
                raise Denied("provider exceeded the reserved token budget")
        except ProviderStopped as reason:
            undelivered = reason.undelivered
            if reason.usage is not None:
                used_input, cached, used_output = (
                    reason.usage["input"],
                    reason.usage["cached"],
                    reason.usage["output"],
                )
            error = str(reason)
        except Denied as reason:
            error = str(reason)
        except TimeoutError:
            error = "provider timed out; review accounting before authorizing a retry"
        except (OSError, ValueError):
            error = "provider transport or response failed; check doctor before retrying"
        if used_input is None and used_output is None:
            recorded = self.db.execute(
                "SELECT input,cached,output FROM model_attempt WHERE job=? AND number=?",
                (job.id, number),
            ).fetchone()
            used_input, cached, used_output = recorded
        charged = (
            used_input + used_output
            if used_input is not None and used_output is not None
            else (0 if undelivered else reserve)
        )
        current = self.job(job.id)
        with self.db:
            self.db.execute(
                "UPDATE model_attempt SET charged = ?, input = ?, cached = ?, output = ?, latency_ms = ? "
                ", provider_config=COALESCE(?,provider_config) WHERE job = ? AND number = ?",
                (
                    charged,
                    used_input,
                    cached,
                    used_output,
                    (time.monotonic_ns() - started) // 1_000_000,
                    local_confirmation,
                    job.id,
                    number,
                ),
            )
            if current.status == "cancelling" or stop.is_set():
                self.update(current, "cancelled", error="cancelled by owner")
            elif error:
                self.update(current, "paused", error=error)
            else:
                self.update(current, "completed", result=json.dumps(model_result))
        return self.job(job.id)

    async def cloud(
        self, job: Job, number: int, thread: str | None, stop: asyncio.Event
    ) -> CloudResult:
        if self.config is None:
            raise Denied("Codex is not configured for this coordinator")
        dispatched = False
        try:
            self.config.check()
            options = self.generation(job.id)
            role = self.role(job.id)
            scope = json.loads(role.scope) if role and role.scope else None
            artifact = str(scope.get("artifact", "")) if isinstance(scope, dict) else ""
            runtime = self.directory / ("codex-" + hashlib.sha256(job.id.encode()).hexdigest()[:24])
            async with asyncio.timeout(options.timeout), codex(self.config, runtime) as app:
                await app.initialize()
                if options.model != MODEL or options.effort:
                    available = await app.catalog()
                    if options.model not in available or (
                        options.effort and options.effort not in available[options.model]
                    ):
                        raise Denied(
                            "Requested Codex model or effort is unavailable; check doctor and prepare a new request"
                        )
                try:
                    identifier = await app.thread(
                        thread, model=options.model, effort=options.effort, artifact=artifact
                    )
                except ProviderStopped as error:
                    if thread is None or str(error) != "provider thread missing":
                        raise
                    identifier = await app.thread(
                        None, model=options.model, effort=options.effort, artifact=artifact
                    )
                with self.db:
                    self.db.execute(
                        "UPDATE model_attempt SET thread = ?, provider_config=? WHERE job = ? AND number = ?",
                        (identifier, json.dumps(app.model_confirmation), job.id, number),
                    )
                if stop.is_set():
                    raise ProviderStopped("provider turn interrupted")

                def turn_started(turn: str) -> None:
                    with self.db:
                        self.db.execute(
                            "UPDATE model_attempt SET turn = ? WHERE job = ? AND number = ?",
                            (turn, job.id, number),
                        )

                dispatched = True
                engineering = isinstance(scope, list) or (
                    isinstance(scope, dict) and ("branch" in scope or bool(artifact))
                )
                try:
                    result = await app.plan(
                        identifier,
                        job.packet,
                        turn_started,
                        stop,
                        engineering=engineering,
                        output_bytes=options.output_bytes,
                        artifact=artifact,
                        file_bytes=scope.get("file_bytes") if isinstance(scope, dict) else None,
                    )
                except ProviderStopped as error:
                    self.record_usage(job.id, number, error.usage)
                    raise
                self.record_usage(job.id, number, result["usage"])
                return result

        except (Denied, OSError, TimeoutError) as error:
            if dispatched:
                raise
            message = (
                str(error)
                if isinstance(error, Denied)
                else ("Codex could not start its sandbox session; check doctor before retrying")
            )
            raise ProviderStopped(f"Before model dispatch: {message}", undelivered=True) from error

    def record_usage(self, key: str, number: int, usage: Usage | None) -> None:
        if usage is not None:
            with self.db:
                self.db.execute(
                    "UPDATE model_attempt SET charged=?,input=?,cached=?,output=? WHERE job=? AND number=?",
                    (
                        usage["input"] + usage["output"],
                        usage["input"],
                        usage["cached"],
                        usage["output"],
                        key,
                        number,
                    ),
                )

    def accept(self, key: str, version: int, digest: str) -> Job:
        job = self.job(key)
        if (
            job.version != version
            or job.status != "completed"
            or job.route != "codex"
            or job.result is None
            or hashlib.sha256(job.result.encode()).hexdigest() != digest
        ):
            raise Denied("current validated plan digest required")
        with self.db:
            self.update(job, "accepted")
        return self.job(key)

    def cancel(self, key: str, version: int) -> Job:
        job = self.job(key)
        if job.version != version or job.status not in {"proposed", "approved", "running"}:
            raise Denied("stale cancellation or model request cannot be cancelled")
        with self.db:
            self.update(job, "cancelling" if key in self.active else "cancelled")
        if key in self.active:
            self.active[key].set()
        return self.job(key)

    def recover(self) -> None:
        with self.db:
            for row in self.db.execute(
                "SELECT id FROM model_job WHERE status IN ('running', 'cancelling')"
            ).fetchall():
                job = self.job(row[0])
                self.update(
                    job,
                    "cancelled" if job.status == "cancelling" else "paused",
                    error="interrupted with provider outcome unknown; reservation retained",
                )
