"""Explicit approval and recoverable compare-and-swap integration."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from typing import cast
from uuid import uuid4

from . import sandbox
from .changes import LocalChanges
from .git_change import Broker, inactive_target, preparation_slot, publish_candidate, source_head
from .sensitive import SECRET
from .store import APPROVAL_SECONDS
from .workflow import ROLES, Workflow, key, read_manifest
from .workspace import Denied


class Integration:
    def __init__(self, db: sqlite3.Connection, changes: LocalChanges, workflows: Workflow) -> None:
        self.db = db
        self.changes = changes
        self.workflows = workflows

    def row(self, name: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM integration WHERE id=?", (name,)).fetchone()
        if row is None:
            raise Denied("integration does not exist")
        return cast(sqlite3.Row, row)

    def view(self, name: str) -> dict[str, object]:
        result = dict(self.row(name))
        result.pop("workspace")
        result.pop("validation")
        if result["receipt"]:
            result["receipt"] = json.loads(result["receipt"])
        return result

    def update(self, row: sqlite3.Row, state: str, **values: str | int | None) -> None:
        fields = "".join(f", {key} = ?" for key in values)
        with self.db:
            updated = self.db.execute(
                f"UPDATE integration SET version=version+1,status=?{fields} WHERE id=? AND version=?",
                (state, *values.values(), row["id"], row["version"]),
            )
            if not updated.rowcount:
                raise Denied("stale integration version")
            self.db.execute(
                "INSERT INTO integration_event(integration,version,status,timestamp) VALUES(?,?,?,?)",
                (row["id"], row["version"] + 1, state, time.time_ns()),
            )

    def broker(self, row: sqlite3.Row) -> Broker:
        return Broker(self.changes.directory / f"integrate-{row['workspace']}")

    def propose(self, name: str, workflow: str, branch: str) -> dict[str, object]:
        key(name)
        plan = self.workflows.row(workflow)
        if plan["status"] != "completed":
            raise Denied("integration requires a completed workflow")
        manifest = read_manifest(plan["manifest"])
        base = str(plan["revision"])
        inactive_target(self.changes.source, branch, base)
        replacements: list[tuple[str, str, str]] = []
        for node in manifest["nodes"]:
            if ROLES[node["role"]].operation != "patch":
                continue
            roles = {n["role"] for n in manifest["nodes"] if n["input"].get("target") == node["id"]}
            change = self.changes.get(self.workflows.change_id(workflow, node["id"]))
            admissible = {"validated", "approved", "committed"}
            if manifest.get("combined_validation"):
                admissible.add("prepared")
            if (
                not {"testing", "review", "security"} <= roles
                or change.base != base
                or change.status not in admissible
            ):
                raise Denied("candidate is missing matching test, review or security evidence")
            replacements.append((change.path, change.expected, change.replacement))
        if not replacements:
            raise Denied("workflow has no changes to integrate")
        existing = self.db.execute("SELECT 1 FROM integration WHERE id=?", (name,)).fetchone()
        if existing is None:
            with self.db:
                self.db.execute(
                    "INSERT INTO integration(id,workflow,branch,base,version,status,workspace) "
                    "VALUES(?,?,?,?,1,'preparing',?)",
                    (name, workflow, branch, base, uuid4().hex),
                )
                self.db.execute(
                    "INSERT INTO integration_event(integration,version,status,timestamp) VALUES(?,1,'preparing',?)",
                    (name, time.time_ns()),
                )
        row = self.row(name)
        if (row["workflow"], row["branch"], row["base"]) != (workflow, branch, base):
            raise Denied("integration key already binds another proposal")
        if row["status"] != "preparing":
            return self.view(name)
        broker = self.broker(row)
        if broker.directory.exists():
            self.update(row, "preparing", workspace=uuid4().hex)
            row = self.row(name)
            broker = self.broker(row)
        try:
            with preparation_slot():
                broker.directory.mkdir(mode=0o700)
                broker.checkout(self.changes.source, base)
                tree = broker.combine(base, replacements)
            digest = hashlib.sha256(json.dumps([workflow, branch, base, tree]).encode()).hexdigest()
            self.update(row, "prepared", tree=tree, digest=digest)
        except (Denied, OSError) as error:
            self.update(
                row,
                "failed",
                error=str(error) if isinstance(error, Denied) else "integration preparation failed",
            )
        return self.view(name)

    def stop(self, row: sqlite3.Row) -> None:
        token = row["validation"]
        if token:
            (self.broker(row).directory / f"permit-{token}").unlink(missing_ok=True)
            sandbox.stop(token)

    async def validate(self, name: str) -> dict[str, object]:
        row = self.row(name)
        if row["status"] != "prepared":
            raise Denied("integration must be prepared first")
        inactive_target(self.changes.source, row["branch"], row["base"])
        token = uuid4().hex
        self.update(row, "validating", validation=token)
        row = self.row(name)
        broker = self.broker(row)
        destination = broker.directory / f"validation-{token}"
        permit = broker.directory / f"permit-{token}"
        result = None
        error = None
        try:
            broker.snapshot(row["tree"], destination)
            permit.touch(mode=0o600, exist_ok=False)
            sandbox.start(token, destination, permit)
            result = await sandbox.wait(token)
            if not result["passed"]:
                error = "combined candidate failed sandboxed validation"
        except (Denied, OSError, TimeoutError) as failure:
            error = str(failure) if isinstance(failure, Denied) else "integration validation failed"
        finally:
            self.stop(row)
        self.update(
            row, "failed" if error else "validated", receipt=json.dumps(result), error=error
        )
        return self.view(name)

    def approve(self, name: str, version: int, digest: str) -> dict[str, object]:
        row = self.row(name)
        if (
            row["status"] not in {"validated", "approved"}
            or row["version"] != version
            or row["digest"] != digest
        ):
            raise Denied("current combined-tree approval required")
        inactive_target(self.changes.source, row["branch"], row["base"])
        self.update(row, "approved", expires=int(time.time()) + APPROVAL_SECONDS)
        return self.view(name)

    def apply(self, name: str, version: int, message: str) -> dict[str, object]:
        row = self.row(name)
        if row["status"] == "integrated":
            return self.view(name)
        if row["status"] == "applying":
            return self.finish(row)
        if (
            row["status"] != "approved"
            or row["version"] != version
            or (row["expires"] or 0) <= int(time.time())
        ):
            raise Denied("current integration approval required")
        if not re.fullmatch(
            r"(?:feat|fix|docs|refactor|chore): [^\x00-\x1f]{5,90}", message
        ) or SECRET.search(message.encode()):
            raise Denied("provide a safe Conventional Commit subject")
        inactive_target(self.changes.source, row["branch"], row["base"])
        broker = self.broker(row)
        broker.entries(row["tree"], scan=True)
        commit = broker.commit_object(
            row["tree"], row["base"], message, row["expires"] - APPROVAL_SECONDS
        )
        self.update(row, "applying", commit_oid=commit)
        return self.finish(self.row(name))

    def finish(self, row: sqlite3.Row) -> dict[str, object]:
        try:
            if source_head(self.changes.source, row["branch"]) != row["commit_oid"]:
                publish_candidate(
                    self.broker(row),
                    self.changes.source,
                    row["branch"],
                    row["base"],
                    row["commit_oid"],
                )
        except Denied as error:
            self.update(row, "blocked", error=str(error))
        else:
            self.update(row, "integrated")
        return self.view(row["id"])

    def recover(self) -> None:
        for row in self.db.execute(
            "SELECT * FROM integration WHERE status IN ('validating','applying')"
        ).fetchall():
            if row["status"] == "validating":
                self.stop(row)
                self.update(row, "prepared", validation=None, error="validation interrupted")
            else:
                self.finish(row)
