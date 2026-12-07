"""Authenticated backup restore and remote mutation recovery on disposable fixtures."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase

from test_local_change import GitFixture

from agent_harness.changes import LocalChanges
from agent_harness.crypto_policy import LEGACY_SUITE, PQ_SUITE, keygen
from agent_harness.git_change import Broker, git
from agent_harness.github_remote import GithubCLI, RemoteEffects, checked_checks
from agent_harness.integration import Integration
from agent_harness.store import open_db
from agent_harness.workflow import Workflow
from agent_harness.workspace import Denied


class BackupAcceptance(GitFixture):
    def test_authenticated_restore_of_refs_state_and_prepared_tree(self) -> None:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "file").write_text("initial\n")
        (self.root / "validate.py").write_text(
            'from pathlib import Path\nassert Path("file").read_text()=="changed\\n"\n'
        )
        (self.root / "indexed.txt").write_text("Committed documentation.\n")
        self.git("add", "file", "validate.py", "indexed.txt")
        self.git("commit", "-qm", "test: create restore fixture")
        self.git("branch", "maintenance")
        self.git("tag", "baseline")
        original = self.git("show-ref", "--head")
        blob = self.git("rev-parse", "main:file")
        cert, private = self.base / "recipient.pem", self.base / "recipient.key"
        subprocess.run(
            [
                "/usr/bin/openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=Restore Fixture",
                "-keyout",
                str(private),
                "-out",
                str(cert),
            ],
            capture_output=True,
            check=True,
            timeout=15,
        )
        private.chmod(0o600)
        key_directory = self.base / "pq"
        keygen(key_directory)
        pq_cert = key_directory / "recipient.pem"
        pq_private = key_directory / "recipient.key"
        rsa_archive = self.base / "legacy.cms"
        reason = "Explicit synthetic legacy migration fixture"
        archive = self.base / "snapshot.cms"
        private_overlay = "unpublished overlay sentinel 4a47069"
        (self.root / "indexed.txt").write_text(private_overlay)
        with self.coordinator():
            self.assertIn("result", self.rpc("index-refresh", branch="main"))
            self.assertIn(
                private_overlay,
                self.rpc("index-query", mode="lexical", query="sentinel", budget=1024)["result"][
                    "context"
                ],
            )
            change = self.task(
                "change-prepare",
                "patch",
                branch="main",
                path="file",
                expected=blob,
                replacement="changed\n",
            )
            self.assertEqual(change["status"], "prepared", change)
            validated = self.task("change-validate", "patch")
            approved = self.task(
                "change-approve", "patch", version=validated["version"], tree=validated["tree"]
            )
            self.assertEqual(approved["status"], "approved")
            request = self.task(
                "model-submit",
                "summary",
                route="ollama",
                packet="The synthetic validation fixture failed.",
            )
            model = self.task(
                "model-approve", "summary", version=request["version"], digest=request["digest"]
            )
            self.assertEqual(model["status"], "approved")
            denied = self.rpc("backup-create", output=str(rsa_archive), recipient=str(cert))
            self.assertIn("error", denied)
            self.assertFalse(rsa_archive.exists())
            allowed = self.rpc(
                "backup-create", output=str(rsa_archive), recipient=str(cert), legacy=reason
            )
            self.assertEqual(allowed["result"]["suite"], LEGACY_SUITE)
            start = time.monotonic()
            receipt = self.rpc("backup-create", output=str(archive), recipient=str(pq_cert))
            elapsed = time.monotonic() - start
            self.assertIn("result", receipt, receipt)
            self.assertEqual(receipt["result"]["assets"], 1)
            self.assertEqual(receipt["result"]["suite"], PQ_SUITE)
            self.assertIn("result", self.rpc("crypto-revoke", recipient=str(pq_cert)))
            self.assertIn(
                "error",
                self.rpc(
                    "backup-create", output=str(self.base / "revoked.cms"), recipient=str(pq_cert)
                ),
            )
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(b"changed\n", archive.read_bytes())
            print(
                f"\nCMS snapshot: {archive.stat().st_size} bytes, {elapsed:.3f} s export",
                flush=True,
            )

        original_state = self.state
        self.state = self.base / "restore-state"
        destination = self.base / "restored-source"
        tampered = self.base / "tampered.cms"
        data = bytearray(archive.read_bytes())
        data[-4] ^= 0x80
        tampered.write_bytes(data)
        self.cli("backup-restore", str(tampered), str(pq_private), str(destination), ok=False)
        self.cli("backup-restore", str(rsa_archive), str(private), str(destination), ok=False)
        self.assertFalse(destination.exists())
        self.assertFalse((self.state / "demo").exists())
        start = time.monotonic()
        self.cli("backup-restore", str(archive), str(pq_private), str(destination))
        print(f"Fresh-profile restore: {time.monotonic() - start:.3f} s", flush=True)
        self.assertEqual(self.git("show-ref", "--head", root=destination), original)
        self.assertEqual((destination / "file").read_text(), "initial\n")
        with self.coordinator():
            restored = self.task("change-show", "patch")
            self.assertEqual(restored["tree"], change["tree"])
            self.assertIn("+changed", self.rpc("change-diff", id="patch")["result"])
            self.assertEqual(restored["status"], "validated")
            self.assertEqual(restored["version"], approved["version"] + 1)
            self.assertIn(
                "error",
                self.rpc(
                    "change-commit",
                    id="patch",
                    version=approved["version"],
                    message="fix: update fixture",
                ),
            )
            self.assertEqual(self.task("model-show", "summary")["status"], "paused")
            self.assertIn("error", self.rpc("model-run", id="summary", version=model["version"]))
            self.assertIn(
                "error", self.rpc("index-query", mode="lexical", query="sentinel", budget=1024)
            )
        self.assertNotIn(
            private_overlay.encode(), (self.state / "demo" / "state.sqlite3").read_bytes()
        )
        self.assertEqual((destination / "indexed.txt").read_text(), "Committed documentation.\n")
        self.assertTrue(original_state.exists())
        self.cli("backup-restore", str(archive), str(pq_private), str(destination), ok=False)
        legacy_destination = self.base / "legacy-source"
        self.cli(
            "backup-restore",
            str(rsa_archive),
            str(private),
            str(legacy_destination),
            "--authorize-legacy-rsa",
            reason,
            project="legacy",
        )
        with closing(sqlite3.connect(self.state / "legacy" / "state.sqlite3")) as db:
            event = db.execute(
                "SELECT reason FROM crypto_event WHERE operation='backup-restored'"
            ).fetchone()
            self.assertEqual(event[0], reason)


class FakeGithub:
    repo = "fixture-owner/disposable-repository"

    def __init__(self, base: str) -> None:
        self.refs = {"main": base}
        self.opened: list[dict[str, Any]] = []
        self.posts = 0
        self.pushes = 0
        self.check_sha = ""
        self.visibility = True
        self.protection = True

    def metadata(self) -> tuple[int, bool]:
        return 777, self.visibility

    def head(self, branch: str) -> str | None:
        return self.refs.get(branch)

    def protected(self, branch: str) -> bool:
        return self.protection and branch == "main"

    def push(self, broker: Broker, branch: str, commit: str) -> None:
        self.refs[branch] = commit
        self.pushes += 1

    def pulls(self, branch: str, base: str) -> list[dict[str, Any]]:
        return self.opened.copy()

    def draft(self, title: str, branch: str, base: str) -> dict[str, Any]:
        self.posts += 1
        self.opened.append(
            {
                "number": 7,
                "draft": True,
                "state": "open",
                "head": {"sha": self.refs[branch], "ref": branch, "repo": {"id": 777}},
                "base": {"ref": base, "sha": self.refs[base], "repo": {"id": 777}},
            }
        )
        raise Denied("synthetic disconnect after GitHub created the draft")

    def checks(self, commit: str) -> list[dict[str, Any]]:
        return [
            {
                "name": "validate",
                "head_sha": self.check_sha,
                "status": "completed",
                "conclusion": "success",
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
        ]

    def issue(self, number: int) -> dict[str, Any]:
        return {"number": number, "state": "open", "title": "Recheck the synthetic fixture"}


class RemoteAcceptance(GitFixture):
    def candidate(
        self, db: sqlite3.Connection, private: Path, root_fd: int, secret: bool = False
    ) -> tuple[Integration, str, str]:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "file").write_text(("gh" + "p_" + "X" * 36) if secret else "initial")
        self.git("add", "file")
        self.git("commit", "-qm", "test: add checkpoint fixture")
        base = self.git("rev-parse", "HEAD")
        blob = self.git("rev-parse", "HEAD:file")
        token = "a" * 32
        broker = Broker(private / f"integrate-{token}")
        broker.directory.mkdir()
        broker.checkout(self.root, base)
        tree = broker.edit(base, "file", blob, "changed")
        commit = broker.commit_object(tree, base, "fix: change fixture", int(time.time()))
        with db:
            db.execute(
                "INSERT INTO workflow VALUES('plan','{}','digest','overlay',?,1,'completed')",
                (base,),
            )
            db.execute(
                "INSERT INTO integration(id,workflow,branch,base,version,status,workspace,tree,commit_oid) "
                "VALUES('validated','plan','main',?,1,'integrated',?,?,?)",
                (base, token, tree, commit),
            )
        changes = LocalChanges(db, private, root_fd)
        return Integration(db, changes, Workflow(db, changes)), base, commit

    def test_remote_intent_reconciles_draft_and_checks_exact_head(self) -> None:
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            project = self.state / "demo"
            with closing(open_db(project)) as db:
                integration, base, commit = self.candidate(db, project, fd)
                client = FakeGithub(base)
                remote = RemoteEffects(db, integration, client)
                client.protection = False
                with self.assertRaisesRegex(Denied, "protection"):
                    remote.propose(
                        "candidate", "validated", "main", "Validate checkpoint", ["validate"]
                    )
                client.protection = True
                proposed = remote.propose(
                    "candidate", "validated", "main", "Validate checkpoint", ["validate"]
                )
                with self.assertRaisesRegex(Denied, "unapproved"):
                    remote.publish("candidate", proposed["version"])
                self.assertEqual(client.pushes, 0)
                approved = remote.approve("candidate", proposed["version"], proposed["digest"])
                with self.assertRaisesRegex(Denied, "synthetic disconnect"):
                    remote.publish("candidate", approved["version"])
                paused = remote.view("candidate")
                self.assertEqual(paused["status"], "pr_intent")
                restored = RemoteEffects(db, integration, client)
                result = restored.reconcile("candidate")
                self.assertEqual(result["status"], "published")
                self.assertEqual(result["pull"], 7)
                self.assertEqual((client.pushes, client.posts), (1, 1))
                with self.assertRaisesRegex(Denied, "stale"):
                    restored.sync_ci("candidate")
                client.check_sha = commit
                self.assertEqual(restored.sync_ci("candidate")["commit"], commit)
                self.assertEqual(restored.sync_issue(8)["number"], 8)
                self.assertEqual(client.head("main"), base)
                client.refs[result["checkpoint"]] = base
                with self.assertRaisesRegex(Denied, "changed"):
                    restored.sync_ci("candidate")
        finally:
            os.close(fd)

    def test_historical_credential_blocks_checkpoint_before_push(self) -> None:
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            project = self.state / "demo"
            with closing(open_db(project)) as db:
                integration, base, _ = self.candidate(db, project, fd, secret=True)
                client = FakeGithub(base)
                remote = RemoteEffects(db, integration, client)
                proposed = remote.propose(
                    "secret", "validated", "main", "Validate checkpoint", ["validate"]
                )
                approved = remote.approve("secret", proposed["version"], proposed["digest"])
                with self.assertRaisesRegex(Denied, "sensitive-data"):
                    remote.publish("secret", approved["version"])
                self.assertEqual(client.pushes, 0)
        finally:
            os.close(fd)


class RemoteTransportTests(TestCase):
    def test_create_only_push_hook_refuses_a_fast_forward_over_existing_checkpoint(self) -> None:
        class LocalGit(GithubCLI):
            def __init__(self, bare: Path) -> None:
                super().__init__("fixture-owner/disposable-repository")
                self.bare = bare

            def command(
                self,
                args: list[str],
                *,
                allow_missing: bool = False,
                env: dict[str, str] | None = None,
            ) -> bytes | None:
                url = f"https://github.com/{self.repo}.git"
                local = [str(self.bare) if item == url else item for item in args]
                local[1:1] = ["-c", "protocol.file.allow=always"]
                return super().command(local, allow_missing=allow_missing, env=env)

        with TemporaryDirectory() as name:
            root = Path(name)
            source = root / "source"
            bare = root / "remote.git"
            git("init", "--template=", "-b", "main", str(source))
            (source / "file").write_text("before")
            git("-C", str(source), "add", "file")
            git("-C", str(source), "commit", "-m", "test: create sample")
            first = git("-C", str(source), "rev-parse", "HEAD").decode().strip()
            blob = git("-C", str(source), "rev-parse", "HEAD:file").decode().strip()
            sandbox = root / "candidate"
            sandbox.mkdir()
            broker = Broker(sandbox)
            broker.checkout(source, first)
            tree = broker.edit(first, "file", blob, "after")
            second = broker.commit_object(tree, first, "fix: update fixture", int(time.time()))
            git("init", "--bare", "--template=", str(bare))
            client = LocalGit(bare)
            branch = "agent-harness/checkpoint/fixture"
            client.push(broker, branch, first)
            self.assertEqual(client.head(branch), first)
            with self.assertRaises(Denied):
                client.push(broker, branch, second)
            self.assertEqual(client.head(branch), first)

    def test_required_check_rejects_stale_timestamp(self) -> None:
        commit = hashlib.sha256(b"fixture").hexdigest()
        with self.assertRaisesRegex(Denied, "stale"):
            checked_checks(
                [
                    {
                        "name": "ci",
                        "head_sha": commit,
                        "status": "completed",
                        "conclusion": "success",
                        "completed_at": "2020-01-01T01:00:00Z",
                    }
                ],
                commit,
                ["ci"],
                int(time.time()),
            )
