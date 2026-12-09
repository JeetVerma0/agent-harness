"""Provider policy, usage and interrupted-job regression tests."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from agent_harness import model_jobs, ollama_provider
from agent_harness.codex_provider import (
    AppServer,
    CodexConfig,
    ProviderStopped,
    native_executable,
    parse_plan,
)
from agent_harness.model_egress import relay
from agent_harness.model_jobs import ModelJobs, RoleRequest
from agent_harness.store import open_db
from agent_harness.workspace import Denied

PACKET = "The temporary storage volume is full."
PLAN = {"summary": "Free local storage.", "steps": ["Review retained fixture files."]}

FAKE_PROVIDER = r"""
import json,sys
scenario=sys.argv[1]
def emit(**msg):
    print(json.dumps(msg), flush=True)
for line in sys.stdin:
    msg=json.loads(line)
    key=msg.get('id')
    op=msg['method']
    if op=='initialize':
        if scenario=='startup':
            break
        emit(id=key,result={'userAgent':'Codex fixture'})
    elif op in {'thread/start','thread/resume'}:
        if scenario=='auth':
            emit(id=key,error={'message':'authentication expired'})
            continue
        thread='thread-fixture'
        if op=='thread/resume':
            thread=msg['params']['threadId']
            if thread=='gone':
                emit(id=key,error={'message':'thread not found'})
                continue
        emit(id=key,result={'thread':{'id':thread},'approvalPolicy':'never',
            'instructionSources':[],'model':'gpt-6.2-sol',
            'sandbox':{'type':'readOnly','networkAccess':False}})
    elif op=='turn/start':
        if scenario=='disconnect':
            break
        emit(id=key,result={'turn':{'id':'turn-fixture'}})
        if scenario=='interrupt':
            continue
        if scenario=='quota':
            emit(method='error',params={'threadId':'thread-fixture','turnId':'turn-fixture',
                'error':{'codexErrorInfo':'usageLimitExceeded'}})
            emit(method='turn/completed',params={'threadId':'thread-fixture',
                'turn':{'id':'turn-fixture','status':'failed'}})
            continue
        if scenario=='tools':
            emit(id=92,method='item/commandExecution/requestApproval',params={})
            continue
        text='{"summary":"Free local storage.","steps":["Review retained fixture files."]}'
        if scenario=='oversized':
            text='x'*7000
        if scenario=='malformed':
            text='{"summary":1}'
        if scenario=='large-edit':
            text=json.dumps({'summary':'Oversized edit','edit':{
                'path':'fixture.py','before':'','after':'é'*3073}}, ensure_ascii=False)
        emit(method='item/completed',params={'threadId':'thread-fixture','turnId':'turn-fixture',
            'item':{'type':'agentMessage','text':text}})
        counters={'threadId':'thread-fixture','turnId':'turn-fixture',
                  'tokenUsage':{'last':{'inputTokens':20,'outputTokens':6,'cachedInputTokens':3}}}
        if scenario!='late':
            emit(method='thread/tokenUsage/updated',params=counters)
            emit(method='thread/tokenUsage/updated',params=counters)
        emit(method='turn/completed',params={'threadId':'thread-fixture',
            'turn':{'id':'turn-fixture','status':'completed'}})
        if scenario=='late':
            emit(method='thread/tokenUsage/updated',params=counters)
    elif op=='turn/interrupt':
        emit(id=key,result={})
"""


@asynccontextmanager
async def fake_app(scenario: str) -> AsyncIterator[AppServer]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        FAKE_PROVIDER,
        scenario,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        yield AppServer(process)
    finally:
        if process.returncode is None:
            process.terminate()
        await process.wait()


class ProviderTests(IsolatedAsyncioTestCase):
    async def test_rejected_and_late_accounting_settles_once(self) -> None:
        with TemporaryDirectory() as scratch, closing(open_db(Path(scratch))) as db:
            jobs = ModelJobs(db, Path(scratch), CodexConfig(Path("/fixture"), Path("/fixture")))
            with (
                patch.object(CodexConfig, "check"),
                patch.object(model_jobs, "exclusive", return_value=nullcontext()),
            ):
                for scenario, state in (
                    ("oversized", "paused"),
                    ("malformed", "paused"),
                    ("large-edit", "paused"),
                    ("late", "completed"),
                ):
                    role = (
                        RoleRequest(
                            "testing", 12000, '{"artifact":"implementation","file_bytes":6144}'
                        )
                        if scenario == "large-edit"
                        else None
                    )
                    job = jobs.submit(scenario, "codex", PACKET, role)
                    ready = jobs.approve(job.id, job.version, job.digest)
                    with patch.object(model_jobs, "codex", return_value=fake_app(scenario)):
                        result = await jobs.run(ready.id, ready.version)
                    self.assertEqual(result.status, state)
                    if scenario == "large-edit":
                        self.assertEqual(
                            result.error,
                            "Model file was 6146 UTF-8 bytes and exceeded the 6144-byte materialization bound",
                        )
                        self.assertIsNone(result.result)
                    attempts = jobs.attempts(job.id)
                    self.assertEqual(len(attempts), 1)
                    self.assertEqual(
                        (attempts[0]["input"], attempts[0]["output"], attempts[0]["charged"]),
                        (20, 6, 26),
                    )
            jobs.recover()
            self.assertEqual(jobs.attempts("oversized")[0]["charged"], 26)

    def test_npm_wrapper_resolves_to_native_package_without_executing_wrapper(self) -> None:
        with TemporaryDirectory() as directory, patch("platform.machine", return_value="x86_64"):
            root = Path(directory)
            package = root / "node_modules/@openai/codex"
            wrapper = package / "bin/codex.js"
            wrapper.parent.mkdir(parents=True)
            (package / "package.json").write_text('{"name":"@openai/codex"}')
            wrapper.write_text("throw new Error('never run the wrapper');")
            native = (
                root
                / "node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex"
            )
            native.parent.mkdir(parents=True)
            native.write_bytes(b"\x7fELF")
            native.chmod(0o700)
            link = root / "codex"
            link.symlink_to(wrapper)
            self.assertEqual(native_executable(link), native)
            native.unlink()
            with self.assertRaisesRegex(Denied, "missing native package"):
                native_executable(link)
            with self.assertRaisesRegex(Denied, "path does not exist"):
                native_executable(root / "missing")

    async def test_protocol_lifecycle_schema_and_interrupt(self) -> None:
        for scenario, expected in (
            ("quota", "quota"),
            ("malformed", "schema"),
            ("tools", "unapproved tool"),
            ("interrupt", "interrupted"),
        ):
            async with fake_app(scenario) as app:
                await app.initialize()
                thread = await app.thread(None)
                self.assertEqual(await app.thread(thread), thread)
                stop = asyncio.Event()

                def checkpoint(turn: str) -> None:
                    self.assertEqual(turn, "turn-fixture")
                    if scenario == "interrupt":
                        stop.set()

                with self.assertRaisesRegex(ProviderStopped, expected):
                    await app.plan(thread, PACKET, checkpoint, stop)

    async def test_unknown_usage_distinguishes_startup_and_dispatched_disconnect(self) -> None:
        with TemporaryDirectory() as scratch, closing(open_db(Path(scratch))) as db:
            jobs = ModelJobs(db, Path(scratch), CodexConfig(Path("/fixture"), Path("/fixture")))
            with (
                patch.object(CodexConfig, "check"),
                patch.object(model_jobs, "exclusive", return_value=nullcontext()),
            ):
                for scenario, expected, charge in (
                    ("startup", "disconnected", 0),
                    ("auth", "codex login", 0),
                    ("disconnect", "disconnected", 12_000),
                ):
                    request = jobs.submit(scenario, "codex", PACKET)
                    ready = jobs.approve(request.id, request.version, request.digest)
                    with patch.object(model_jobs, "codex", return_value=fake_app(scenario)):
                        paused = await jobs.run(ready.id, ready.version)
                    self.assertEqual(paused.status, "paused")
                    self.assertIn(expected, paused.error or "")
                    attempt = jobs.attempts(paused.id)[0]
                    self.assertEqual(attempt["charged"], charge)
                    self.assertIsNone(attempt["input"])
        self.assertEqual(parse_plan(json.dumps(PLAN)), PLAN)
        edit = {"path": "app.py", "before": "", "after": "def main():\n    return 0\n"}
        self.assertEqual(
            parse_plan(
                json.dumps({"summary": "Add entry point.", "edit": edit}), artifact="implementation"
            ),
            {"summary": "Add entry point.", "steps": [json.dumps(edit)]},
        )
        with self.assertRaisesRegex(ProviderStopped, "edit does not match"):
            parse_plan(
                json.dumps({"summary": "Invalid edit.", "edit": {**edit, "after": None}}),
                artifact="implementation",
            )

    async def test_proxy_rejects_other_hosts_and_dials_only_the_allowed_target(self) -> None:
        calls: list[tuple[str, int]] = []

        async def remote(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(await reader.read(32))
            await writer.drain()
            writer.close()

        host = await asyncio.start_server(remote, "127.0.0.1", 0)
        async with host:
            port = host.sockets[0].getsockname()[1]

            async def dial(
                name: str, target_port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                calls.append((name, target_port))
                return await asyncio.open_connection("127.0.0.1", port)

            proxy = await asyncio.start_server(
                lambda reader, writer: relay(reader, writer, dial),
                "127.0.0.1",
                0,
                limit=8192,
            )
            async with proxy:
                proxy_port = proxy.sockets[0].getsockname()[1]
                for target, allowed in (
                    ("127.0.0.1:443", False),
                    ("chatgpt.com.evil.example:443", False),
                    ("chatgpt.com:8443", False),
                    ("chatgpt.com:443", True),
                ):
                    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
                    try:
                        writer.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                        result = await reader.readuntil(b"\r\n\r\n")
                        self.assertIn(b"200" if allowed else b"403", result)
                        if allowed:
                            writer.write(b"synthetic payload")
                            await writer.drain()
                            self.assertEqual(await reader.readexactly(17), b"synthetic payload")
                    finally:
                        writer.close()
                        await writer.wait_closed()
                self.assertEqual(calls, [("chatgpt.com", 443)])

    async def test_approved_packet_quota_recovery_and_missing_thread(self) -> None:
        with TemporaryDirectory() as name:
            directory = Path(name)
            with (
                closing(open_db(directory)) as db,
                patch.object(CodexConfig, "check"),
                # This protocol fake does not occupy the actual provider slot.
                patch.object(model_jobs, "exclusive", side_effect=lambda *_: nullcontext()),
            ):
                jobs = ModelJobs(db, directory, CodexConfig(Path("/fixture"), Path("/fixture")))
                initial = jobs.submit("request", "codex", PACKET)
                with self.assertRaisesRegex(Denied, "approval"):
                    await jobs.run(initial.id, initial.version)
                with self.assertRaisesRegex(Denied, "stale"):
                    jobs.approve(initial.id, initial.version, "wrong")
                ready = jobs.approve(initial.id, initial.version, initial.digest)
                with patch.object(model_jobs, "codex", side_effect=lambda *_: fake_app("quota")):
                    paused = await jobs.run(ready.id, ready.version)
                self.assertEqual(paused.status, "paused")
                self.assertIn("quota", paused.error or "")
                self.assertEqual(jobs.attempts(initial.id)[0]["charged"], 12_000)

                # A disappeared rollout is reconstructed from the same approved packet.
                with db:
                    db.execute("UPDATE model_attempt SET thread='gone' WHERE job='request'")
                ready = jobs.approve(paused.id, paused.version, paused.digest)
                with patch.object(model_jobs, "codex", side_effect=lambda *_: fake_app("ok")):
                    complete = await jobs.run(ready.id, ready.version)
                self.assertEqual(complete.status, "completed")
                self.assertEqual(jobs.attempts(initial.id)[1]["charged"], 26)
                self.assertEqual(jobs.attempts(initial.id)[1]["cached"], 3)
                digest = jobs.view(complete)["result_digest"]
                self.assertEqual(
                    jobs.accept(complete.id, complete.version, str(digest)).status, "accepted"
                )

    async def test_restart_preserves_unknown_charge_and_requires_renewed_approval(self) -> None:
        with TemporaryDirectory() as name, closing(open_db(Path(name))) as db:
            jobs = ModelJobs(db, Path(name), None)
            proposed = jobs.submit("offline", "ollama", PACKET)
            approved = jobs.approve(proposed.id, proposed.version, proposed.digest)
            with db:
                jobs.update(approved, "running")
                db.execute(
                    "INSERT INTO model_attempt(job,number,charged) VALUES ('offline',1,5000)"
                )
            jobs.recover()
            recovered = jobs.job(proposed.id)
            self.assertEqual(recovered.status, "paused")
            self.assertEqual(jobs.attempts(proposed.id)[0]["charged"], 5000)
            self.assertIsNone(jobs.attempts(proposed.id)[0]["input"])
            with self.assertRaisesRegex(Denied, "approval"):
                await jobs.run(recovered.id, recovered.version)
            with self.assertRaisesRegex(Denied, "credential"):
                jobs.submit("restricted", "ollama", "fixture " + "gh" + "p_" + "X" * 36)


class OllamaContractTests(TestCase):
    def test_summary_semantics_and_embedding_validation(self) -> None:
        generation: dict[str, Any] = {
            "model": "qwen3:4b",
            "done_reason": "stop",
            "prompt_eval_count": 60,
            "eval_count": 10,
            "response": json.dumps({"summary": PACKET}),
        }
        embedding = {
            "model": "qwen3-embedding:0.6b",
            "prompt_eval_count": 12,
            "embeddings": [[1.0] + [0.0] * 1023],
        }
        with patch.object(ollama_provider, "request", side_effect=[generation, embedding]):
            result = ollama_provider.local_summary(PACKET)
        self.assertEqual(result["summary"], PACKET)
        self.assertEqual(result["input"], 72)
        generation["response"] = '{"summary":"A fabricated text example."}'
        with (
            patch.object(ollama_provider, "request", return_value=generation),
            self.assertRaisesRegex(Denied, "source-grounding"),
        ):
            ollama_provider.local_summary(PACKET)

    def test_multiple_sentences_cannot_pass_as_the_summary(self) -> None:
        packet = PACKET + " A build fixture failed."
        response = {
            "model": "qwen3:4b",
            "done_reason": "stop",
            "response": json.dumps({"summary": packet}),
        }
        with (
            patch.object(ollama_provider, "request", return_value=response),
            self.assertRaisesRegex(Denied, "source-grounding"),
        ):
            ollama_provider.local_summary(packet)
