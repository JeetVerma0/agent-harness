"""Real Git worktrees, kernel isolation and durable change acceptance."""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

from test_offline import CoordinatorFixture

from agent_harness import sandbox
from agent_harness.store import SCHEMA, open_db

CRASH_COMMIT = """
import os
import signal
from agent_harness.git_change import Broker
original = Broker.advance
def advance(self, base, commit):
    original(self, base, commit)
    os.kill(os.getpid(), signal.SIGKILL)
Broker.advance = advance
"""

CRASH_VALIDATE = """
import os
import signal
from agent_harness import sandbox
original = sandbox.start
def start(*args):
    original(*args)
    os.kill(os.getpid(), signal.SIGKILL)
sandbox.start = start
"""

VALIDATOR = """\
from pathlib import Path
p = Path("/tmp/clean-build")
assert not p.exists()
p.write_text(Path("file").read_text().upper())
assert p.read_text() == "FIXED\\n"
"""


class GitFixture(CoordinatorFixture):
    audit = ""

    def git(self, *args: str, root: Path | None = None) -> str:
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root or self.root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=20,
        ).strip()


class LocalChangeAcceptance(GitFixture):
    def initialize(self, validator: str = VALIDATOR) -> str:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "file").write_text("old\n")
        (self.root / "validate.py").write_text(validator)
        self.git("add", "file", "validate.py")
        self.git("commit", "-qm", "test: add fixture")
        return self.git("rev-parse", "HEAD:file")

    def prepare(self, key: str, expected: str, replacement: str = "fixed\n") -> dict[str, Any]:
        return self.task(
            "change-prepare",
            key,
            branch="main",
            path="file",
            expected=expected,
            replacement=replacement,
        )

    def approve(self, key: str, validated: dict[str, Any]) -> dict[str, Any]:
        return self.task(
            "change-approve", key, version=validated["version"], tree=validated["tree"]
        )

    def test_schema_migration_preserves_existing_task_and_event(self) -> None:
        legacy = self.base / "legacy"
        legacy.mkdir(mode=0o700)
        with closing(sqlite3.connect(legacy / "state.sqlite3")) as db, db:
            db.executescript(SCHEMA)
            db.execute(
                "INSERT INTO task(id, path, version, status) VALUES ('old', 'file', 1, 'pending')"
            )
            db.execute(
                "INSERT INTO event(task, version, status, timestamp) VALUES ('old', 1, 'pending', 1)"
            )
        with closing(open_db(legacy)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(
                db.execute("SELECT status FROM task WHERE id = 'old'").fetchone()[0], "pending"
            )
            self.assertEqual(db.execute("SELECT task FROM event").fetchone()[0], "old")
            self.assertEqual(db.execute("SELECT count(*) FROM change_event").fetchone()[0], 0)

    def test_dirty_tree_two_clean_validations_and_local_commit(self) -> None:
        blob = self.initialize()
        base = self.git("rev-parse", "HEAD")
        (self.root / "file").write_text("user working edit\n")
        (self.root / "untracked").write_text("keep\n")
        original_status = self.git("status", "--porcelain")
        with self.coordinator():
            receipts = []
            for key in ("build1", "build2"):
                change = self.prepare(key, blob)
                self.assertEqual(change["status"], "prepared", change)
                diff = self.rpc("change-diff", id=key)["result"]
                self.assertIn("+fixed", diff)
                self.assertNotIn("user working edit", diff)
                self.assertIn(
                    "error",
                    self.rpc(
                        "change-commit",
                        id=key,
                        version=change["version"],
                        message="fix: repair fixture",
                    ),
                )
                validated = self.task("change-validate", key)
                self.assertEqual(validated["status"], "validated", validated)
                receipts.append(validated["receipt"])
            self.assertEqual(receipts[0]["exit_status"], 0)
            print(f"\nClean fixture sandbox receipts: {json.dumps(receipts)}", flush=True)
            self.assertIn(
                "error",
                self.rpc(
                    "change-approve", id="build2", version=validated["version"], tree="f" * 40
                ),
            )
            approved = self.approve("build2", validated)
            committed = self.task(
                "change-commit",
                "build2",
                version=approved["version"],
                message="fix: repair fixture",
            )
            self.assertEqual(committed["status"], "committed", committed)
            self.assertEqual(
                self.task(
                    "change-commit",
                    "build2",
                    version=approved["version"],
                    message="fix: repair fixture",
                ),
                committed,
            )
            candidate = next(
                worktree
                for worktree in (self.state / "demo").glob("work-*/worktree")
                if self.git("rev-parse", "HEAD", root=worktree) == committed["commit_oid"]
            )
            self.assertEqual(self.git("show", "HEAD:file", root=candidate), "fixed")
            self.assertEqual(
                self.git("log", "-1", "--format=%s", root=candidate), "fix: repair fixture"
            )
            self.assertEqual(self.git("status", "--porcelain", root=candidate), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), base)
        self.assertEqual(self.git("status", "--porcelain"), original_status)
        self.assertEqual((self.root / "untracked").read_text(), "keep\n")

    def test_empty_stale_secret_and_cross_project_denials(self) -> None:
        blob = self.initialize()
        other = self.base / "other"
        other.mkdir()
        self.cli("register", str(other), project="other")
        with self.coordinator(), self.coordinator("other"):
            self.assertEqual(self.prepare("empty", blob, "old\n")["status"], "empty")
            self.assertEqual(self.prepare("wrong", "0" * len(blob))["status"], "failed")
            self.assertIn(
                "error",
                self.rpc(
                    "change-prepare",
                    id="secret",
                    branch="main",
                    path="file",
                    expected=blob,
                    replacement="gh" + "p_" + "X" * 36,
                ),
            )
            self.assertIn(
                "error",
                self.rpc(
                    "change-prepare",
                    id="traversal",
                    branch="main",
                    path="../outside",
                    expected=blob,
                    replacement="fixture",
                ),
            )
            self.assertEqual(self.prepare("stale", blob)["status"], "prepared")
            self.assertIn("error", self.rpc("change-show", id="stale", project="other"))
            validated = self.task("change-validate", "stale")
            approved = self.approve("stale", validated)
            self.git("commit", "--allow-empty", "-qm", "test: move source ref")
            self.assertIn(
                "error",
                self.rpc(
                    "change-commit",
                    id="stale",
                    version=approved["version"],
                    message="fix: repair fixture",
                ),
            )
            self.assertIsNone(self.task("change-show", "stale")["commit_oid"])

    def test_indirect_source_object_store_is_denied(self) -> None:
        blob = self.initialize()
        outside = self.base / "outside"
        outside.write_text("not part of the project")
        objects = self.root / ".git" / "objects"
        (objects / "linked-object").symlink_to(outside)
        with self.coordinator():
            change = self.prepare("indirect", blob)
            self.assertEqual(change["status"], "failed")
            self.assertIn("indirect", change["error"])

    def test_kernel_isolation_and_process_limit(self) -> None:
        canary = self.base / "host-canary"
        canary.write_text("private\n")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            blob = self.initialize(f"""\
import errno
import os
from pathlib import Path
import signal
import socket
import sqlite3
import time

assert not Path({str(canary)!r}).exists()
assert not Path("/workspace/.git").exists()
assert set(os.environ) <= {{"LC_CTYPE", "HOME"}}
assert os.environ["HOME"] == "/tmp"
assert len(os.sched_getaffinity(0)) <= 4
try:
    os.sched_setaffinity(0, set(range(20)))
except OSError:
    pass
else:
    raise AssertionError("could change CPU affinity")
assert int(Path("/proc/self/status").read_text().split("CapEff:")[1].split()[0], 16) == 0
assert os.statvfs("/tmp").f_blocks * os.statvfs("/tmp").f_frsize <= 5 * 1024**3
try:
    Path("/workspace/file").write_text("forbidden")
except OSError as error:
    assert error.errno == errno.EROFS
else:
    raise AssertionError("workspace writable")
with socket.socket() as client:
    assert client.connect_ex(("127.0.0.1", {port})) != 0
children = []
try:
    for _ in range(64):
        try:
            pid = os.fork()
        except OSError as error:
            assert error.errno == errno.EAGAIN
            break
        if pid == 0:
            time.sleep(20)
            os._exit(1)
        children.append(pid)
    else:
        raise AssertionError("cgroup process limit not enforced")
    assert children
finally:
    for pid in children:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
assert Path("file").read_text() == "fixed\\n"
""")
            with self.coordinator():
                self.assertEqual(self.prepare("isolation", blob)["status"], "prepared")
                validated = self.task("change-validate", "isolation")
                self.assertEqual(validated["status"], "validated", validated)
                print(
                    f"\nIsolation fixture receipt: {json.dumps(validated['receipt'])}", flush=True
                )

    def test_cancel_stops_service_and_child_group(self) -> None:
        blob = self.initialize("import os,time\nos.fork()\ntime.sleep(40)\n")
        with self.coordinator(), ThreadPoolExecutor(1) as pool:
            self.assertEqual(self.prepare("cancel", blob)["status"], "prepared")
            result = pool.submit(self.task, "change-validate", "cancel")
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                service = sandbox.settings("agent-harness-validation.service")
                control = service.get("ControlGroup")
                if service.get("SubState") == "running" and control:
                    cgroup = Path("/sys/fs/cgroup") / control.lstrip("/")
                    if len((cgroup / "cgroup.procs").read_text().splitlines()) >= 4:
                        break
                time.sleep(0.05)
            else:
                self.fail("no sandbox child group observed")
            change = self.task("change-show", "cancel")
            self.assertEqual(
                self.task("change-cancel", "cancel", version=change["version"])["status"],
                "cancelled",
            )
            self.assertEqual(result.result(5)["status"], "cancelled")
            self.assertTrue(
                not cgroup.exists() or not (cgroup / "cgroup.procs").read_text().strip()
            )

    def test_restart_revokes_interrupted_validation(self) -> None:
        blob = self.initialize("import time\ntime.sleep(30)\n")
        with self.coordinator(bootstrap=CRASH_VALIDATE) as process:
            self.assertEqual(self.prepare("interrupted", blob)["status"], "prepared")
            with self.assertRaises((json.JSONDecodeError, ConnectionResetError)):
                self.rpc("change-validate", id="interrupted")
            self.assertEqual(process.wait(timeout=5), -9)
        with self.coordinator():
            change = self.task("change-show", "interrupted")
            self.assertEqual(change["status"], "prepared", change)
            self.assertIsNone(change["receipt"])
            self.assertEqual(change["error"], "validation interrupted")
            self.assertFalse(list((self.state / "demo").glob("work-*/permit-*")))
            service = sandbox.settings("agent-harness-validation.service")
            self.assertIn(service.get("ActiveState"), {"inactive", "failed"})

    def test_restart_reconciles_commit_after_branch_update(self) -> None:
        blob = self.initialize()
        with self.coordinator(bootstrap=CRASH_COMMIT) as process:
            self.assertEqual(self.prepare("crash", blob)["status"], "prepared")
            validated = self.task("change-validate", "crash")
            approved = self.approve("crash", validated)
            with self.assertRaises((json.JSONDecodeError, ConnectionResetError)):
                self.rpc(
                    "change-commit",
                    id="crash",
                    version=approved["version"],
                    message="fix: repair fixture",
                )
            self.assertEqual(process.wait(timeout=5), -9)
        with self.coordinator():
            committed = self.task("change-show", "crash")
            self.assertEqual(committed["status"], "committed", committed)
            events = self.rpc("change-events", id="crash", after=0)["result"]
            self.assertEqual([e["status"] for e in events].count("committed"), 1)
