"""Acceptance tests using disposable workspaces and real coordinator processes."""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, cast

OFFLINE = """
import socket
import sys

def enforce_offline(event, args):
    if event == "socket.__new__" and args[1] != socket.AF_UNIX:
        raise AssertionError("unexpected non-Unix socket")
    if event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"}:
        raise AssertionError("unexpected child process")
sys.addaudithook(enforce_offline)
"""

CRASH = """
import os
import signal
import sys
from agent_harness.__main__ import main
from agent_harness.store import TaskStore

target, boundary, *args = sys.argv[1:]
def kill():
    os.kill(os.getpid(), signal.SIGKILL)
event = TaskStore.event
def before(self, key, version, status):
    event(self, key, version, status)
    if status == target:
        kill()
transition = TaskStore.transition
def after(self, task, status, **kwargs):
    result = transition(self, task, status, **kwargs)
    if status == target:
        kill()
    return result
submit = TaskStore.submit
def after_submit(self, *args):
    result = submit(self, *args)
    if target == "pending":
        kill()
    return result
if boundary == "before":
    TaskStore.event = before
else:
    TaskStore.transition = after
    TaskStore.submit = after_submit
raise SystemExit(main(args))
"""


class CoordinatorFixture(unittest.TestCase):
    audit = OFFLINE

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ah-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.state = self.base / "state"
        self.root = self.base / "root"
        self.root.mkdir()
        (self.root / "file").write_bytes(b"abc")
        self.cli("register", str(self.root))

    def args(self, project: str) -> list[str]:
        return ["--state", str(self.state), "--project", project]

    def cli(
        self, *args: str, project: str = "demo", ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-m", "agent_harness", *self.args(project), *args],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return result

    @contextmanager
    def coordinator(
        self,
        project: str = "demo",
        crash: tuple[str, str] | None = None,
        bootstrap: str | None = None,
    ) -> Iterator[subprocess.Popen[str]]:
        entry = "\nfrom agent_harness.__main__ import main\nraise SystemExit(main())"
        launcher = [sys.executable, "-c", self.audit + (bootstrap or "") + entry]
        if crash:
            launcher = [sys.executable, "-c", self.audit + CRASH, *crash]
        with subprocess.Popen(
            [*launcher, *self.args(project), "serve"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                assert process.stdout is not None
                self.assertTrue(select.select([process.stdout], [], [], 10)[0], "startup timed out")
                line = process.stdout.readline()
                if not line:
                    self.fail(process.communicate(timeout=5)[1])
                self.assertEqual(line.strip(), "ready")
                yield process
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=10)

    def rpc(self, op: str, *, project: str | int = "demo", **kwargs: str | int) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(self.state / str(project) / "control.sock"))
            client.sendall(json.dumps({"op": op, **kwargs}).encode() + b"\n")
            with client.makefile("rb") as stream:
                return cast(dict[str, Any], json.loads(stream.readline()))

    def task(self, op: str, key: str, **kwargs: str | int) -> dict[str, Any]:
        response = self.rpc(op, id=key, **kwargs)
        self.assertIn("result", response, response)
        return cast(dict[str, Any], response["result"])


class OfflineAcceptance(CoordinatorFixture):
    def test_clean_profile_cli_lock_and_isolation(self) -> None:
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        other = self.base / "other"
        other.mkdir()
        (other / "file").write_bytes(b"012345")
        self.cli("register", str(other), project="other")
        self.cli("register", str(self.root), project="duplicate", ok=False)
        doctor = subprocess.check_output(
            [sys.executable, "-m", "agent_harness", "--state", str(self.state), "doctor"], text=True
        )
        self.assertTrue(json.loads(doctor)["openat2"])
        with self.coordinator(), self.coordinator("other"):
            self.assertIn("lock already held", self.cli("serve", ok=False).stderr)
            self.assertEqual((self.state / "demo" / "control.sock").stat().st_mode & 0o777, 0o600)
            self.assertEqual((self.state / "demo" / "state.sqlite3").stat().st_mode & 0o777, 0o600)
            self.cli("submit", "same", "file")
            self.cli("show", "same", project="other", ok=False)
            self.cli("approve", "same", "2", ok=False)
            self.cli("approve", "same", "1")
            self.assertEqual(json.loads(self.cli("run", "same").stdout)["size"], 3)
            self.cli("submit", "same", "file", project="other")
            self.cli("approve", "same", "1", project="other")
            self.assertEqual(json.loads(self.cli("run", "same", project="other").stdout)["size"], 6)
            self.assertEqual(len(json.loads(self.cli("events").stdout)), 4)
            self.cli("submit", "cancel", "file")
            self.cli("cancel", "cancel", "1")
            self.cli("run", "cancel", ok=False)
        with self.coordinator():
            self.assertEqual(self.task("show", "cancel")["status"], "cancelled")

    def test_unsafe_paths_and_stale_approval(self) -> None:
        external = self.base / "external"
        external.write_bytes(b"external")
        (self.root / "symlink").symlink_to(external)
        (self.root / "parent").symlink_to(self.base, target_is_directory=True)
        (self.root / "hardlink").hardlink_to(external)
        with self.coordinator():
            for path in ("../external", "/external", "a/../file", "a//file"):
                self.assertIn("error", self.rpc("submit", id="traversal", path=path))
            for key, path in enumerate(("symlink", "parent/external", "hardlink", "missing")):
                name = str(key)
                self.task("submit", name, path=path)
                self.assertIn("error", self.rpc("run", id=name))
                self.task("approve", name, version=1)
                task = self.task("run", name)
                self.assertEqual(task["status"], "failed")
                self.assertIsNone(task["size"])
            self.task("submit", "expired", path="file")
            self.task("approve", "expired", version=1)
        with closing(sqlite3.connect(self.state / "demo" / "state.sqlite3")) as db, db:
            db.execute("UPDATE task SET expires = 0 WHERE id = 'expired'")
        with self.coordinator():
            self.assertIn("error", self.rpc("run", id="expired"))
            self.assertIn("error", self.rpc("approve", id="expired", version=1))
            self.task("approve", "expired", version=2)
            self.assertEqual(self.task("run", "expired")["size"], 3)
            self.assertIn("error", self.rpc("submit", id="expired", path="other"))
        self.root.rename(self.base / "old-root")
        self.root.mkdir()
        self.assertIn("root identity changed", self.cli("serve", ok=False).stderr)

    def test_sigkill_before_and_after_each_transition(self) -> None:
        operations: dict[str, tuple[str, dict[str, str | int], list[str]]] = {
            "pending": ("submit", {"path": "file"}, []),
            "approved": ("approve", {"version": 1}, ["pending"]),
            "running": ("run", {}, ["pending", "approved"]),
            "completed": ("run", {}, ["pending", "approved", "running"]),
            "failed": ("run", {}, ["pending", "approved", "running"]),
            "cancelled": ("cancel", {"version": 1}, ["pending"]),
        }
        for status, (op, fields, prefix) in operations.items():
            for boundary in ("before", "after"):
                for trial in range(20):
                    with self.subTest(status=status, boundary=boundary, trial=trial):
                        # Fresh project DB means every event is available in one page.
                        trial_name = f"{status}-{boundary}-{trial}"
                        project = "demo"
                        self.state = self.base / f"{trial_name}-state"
                        root = self.base / trial_name
                        root.mkdir()
                        (root / "file").write_bytes(b"x")
                        self.cli("register", str(root), project=project)
                        path = "missing" if status == "failed" else "file"
                        with self.coordinator(project, (status, boundary)) as process:
                            if prefix:
                                self.rpc("submit", project=project, id="key", path=path)
                            if "approved" in prefix:
                                self.rpc("approve", project=project, id="key", version=1)
                            with self.assertRaises((json.JSONDecodeError, ConnectionResetError)):
                                self.rpc(op, project=project, id="key", **fields)
                            self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                        with closing(sqlite3.connect(self.state / project / "state.sqlite3")) as db:
                            committed = [
                                row[0]
                                for row in db.execute("SELECT status FROM event ORDER BY seq")
                            ]
                        self.assertEqual(
                            committed, prefix + ([status] if boundary == "after" else [])
                        )
                        with self.coordinator(project):
                            if not committed:
                                self.rpc("submit", project=project, id="key", path=path)
                            current = self.rpc("show", project=project, id="key")["result"]
                            if current["status"] == "pending":
                                if status == "cancelled":
                                    self.rpc("cancel", project=project, id="key", version=1)
                                else:
                                    self.rpc("approve", project=project, id="key", version=1)
                            if status != "cancelled":
                                first = self.rpc("run", project=project, id="key")
                                self.assertEqual(first, self.rpc("run", project=project, id="key"))
                                terminal = "failed" if status == "failed" else "completed"
                                self.assertEqual(first["result"]["status"], terminal)
                            events = self.rpc("events", project=project, after=0)["result"]
                            actual = [event["status"] for event in events]
                            expected = (
                                ["pending", "cancelled"]
                                if status == "cancelled"
                                else [
                                    "pending",
                                    "approved",
                                    "running",
                                    "failed" if status == "failed" else "completed",
                                ]
                            )
                            self.assertEqual(actual, expected)
                            self.assertEqual(actual[: len(committed)], committed)
                            self.assertEqual(
                                [e["version"] for e in events], list(range(1, len(events) + 1))
                            )

    def test_1000_task_resource_budget(self) -> None:
        with self.coordinator() as process:
            started = time.monotonic()
            for index in range(1000):
                key = f"task-{index}"
                self.task("submit", key, path="file")
                self.task("approve", key, version=1)
                self.assertEqual(self.task("run", key)["size"], 3)
            status = Path(f"/proc/{process.pid}/status").read_text().splitlines()
            peak_kib = int(next(line for line in status if line.startswith("VmHWM:")).split()[1])
            with closing(sqlite3.connect(self.state / "demo" / "state.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM event").fetchone()[0], 4000)
            elapsed = time.monotonic() - started
            counters = Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()
            cpu_seconds = (int(counters[11]) + int(counters[12])) / os.sysconf("SC_CLK_TCK")
            state_bytes = sum(
                file.stat().st_size for file in (self.state / "demo").glob("state.sqlite3*")
            )
            print(
                f"\n1,000 completed tasks: {peak_kib} KiB peak RSS, {elapsed:.2f} s elapsed, "
                f"{cpu_seconds:.2f} s coordinator CPU, {state_bytes} SQLite bytes",
                flush=True,
            )
            self.assertLess(peak_kib, 256 * 1024)


if __name__ == "__main__":
    unittest.main()
