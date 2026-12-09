"""Durable local change lifecycle and Git/sandbox coordination."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

from . import dependency, sandbox
from .git_change import OID, Broker, change_path, preparation_slot, source_head
from .sensitive import SECRET
from .store import APPROVAL_SECONDS
from .workspace import Denied

POLICY = 1
FILE_BYTES = 4096
REVIEWED_FILE_BYTES = 6144
IMPLEMENTATION_TARGET_BYTES = 3500


def file_size_error(actual: int, limit: int) -> str:
    return (
        f"Model file was {actual} UTF-8 bytes and exceeded the {limit}-byte materialization bound"
    )


@dataclass(frozen=True)
class Change:
    id: str
    version: int
    status: str
    branch: str
    base: str
    path: str
    expected: str
    replacement: str
    workspace: str | None
    tree: str | None
    validation: str | None
    receipt: str | None
    expires: int | None
    approval_policy: int | None
    commit_oid: str | None
    error: str | None


class ChangeView(TypedDict):
    id: str
    version: int
    status: str
    branch: str
    base: str
    path: str
    tree: str | None
    commit_oid: str | None
    receipt: sandbox.Receipt | None
    error: str | None


class ChangeEvent(TypedDict):
    seq: int
    version: int
    status: str
    timestamp: int


def view(change: Change) -> ChangeView:
    return {
        "id": change.id,
        "version": change.version,
        "status": change.status,
        "branch": change.branch,
        "base": change.base,
        "path": change.path,
        "tree": change.tree,
        "commit_oid": change.commit_oid,
        "receipt": json.loads(change.receipt) if change.receipt else None,
        "error": change.error,
    }


class LocalChanges:
    def __init__(self, db: sqlite3.Connection, directory: Path, root_fd: int) -> None:
        self.db = db
        self.directory = directory
        self.source = Path(f"/proc/{os.getpid()}/fd/{root_fd}")
        self.preparing: set[str] = set()

    def get(self, key: str) -> Change:
        row = self.db.execute("SELECT * FROM local_change WHERE id = ?", (key,)).fetchone()
        if row is None:
            raise Denied("local change does not exist in this project")
        return Change(**dict(row))

    def history(self, key: str, after: int) -> list[ChangeEvent]:
        self.get(key)
        rows = self.db.execute(
            "SELECT seq, version, status, timestamp FROM change_event "
            "WHERE change_id = ? AND seq > ? ORDER BY seq LIMIT 100",
            (key, after),
        )
        return [
            ChangeEvent(seq=row[0], version=row[1], status=row[2], timestamp=row[3]) for row in rows
        ]

    def event(self, key: str, version: int, status: str) -> None:
        self.db.execute(
            "INSERT INTO change_event(change_id, version, status, timestamp) VALUES (?, ?, ?, ?)",
            (key, version, status, time.time_ns()),
        )

    def transition(self, change: Change, status: str, **fields: str | int | None) -> Change:
        # Internal field names come exclusively from the fixed transition methods below.
        assignments = ", ".join(f"{name} = ?" for name in fields)
        extra = f", {assignments}" if fields else ""
        with self.db:
            row = self.db.execute(
                f"UPDATE local_change SET version = version + 1, status = ?{extra} "
                "WHERE id = ? AND version = ?",
                (status, *fields.values(), change.id, change.version),
            )
            if row.rowcount != 1:
                raise Denied("stale local change version")
            self.event(change.id, change.version + 1, status)
        return self.get(change.id)

    def current_base(self, change: Change) -> None:
        if source_head(self.source, change.branch) != change.base:
            raise Denied("source branch moved since preparation")

    def broker(self, change: Change) -> Broker:
        if change.workspace is None:
            raise Denied("local change has no worktree")
        return Broker(self.directory / f"work-{change.workspace}")

    def prepare_intent(
        self,
        key: str,
        branch: str,
        path: str,
        expected: str,
        replacement: str,
        *,
        fix: dependency.Fix | None = None,
        reviewed_file_bytes: int = FILE_BYTES,
    ) -> Change:
        change_path(path)
        if path == "validate.py":
            raise Denied("the validation entry point belongs to the approved base")
        if (path == dependency.LOCKFILE) != (fix is not None):
            raise Denied("use the scoped dependency repair operation for the release lock")
        data = replacement.encode("utf-8")
        if (
            reviewed_file_bytes not in {FILE_BYTES, REVIEWED_FILE_BYTES}
            or not OID.fullmatch(expected)
            or b"\0" in data
            or SECRET.search(data)
        ):
            raise Denied("invalid expected blob or replacement payload")
        if len(data) > reviewed_file_bytes:
            raise Denied(file_size_error(len(data), reviewed_file_bytes))
        row = self.db.execute("SELECT 1 FROM local_change WHERE id = ?", (key,)).fetchone()
        if row is None:
            base = source_head(self.source, branch)
            with self.db:
                self.db.execute(
                    "INSERT INTO local_change"
                    "(id, version, status, branch, base, path, expected, replacement) "
                    "VALUES (?, 1, 'preparing', ?, ?, ?, ?, ?)",
                    (key, branch, base, path, expected, replacement),
                )
                self.event(key, 1, "preparing")
                if fix is not None:
                    self.db.execute(
                        "INSERT INTO dependency_fix VALUES (?,?,?,?,?,?)",
                        (key, fix.wheel, fix.sha256, fix.previous, fix.name, fix.version),
                    )
        change = self.get(key)
        if fix != self.dependency_fix(key):
            raise Denied("operation key already binds a different dependency artifact")
        if (change.branch, change.path, change.expected, change.replacement) != (
            branch,
            path,
            expected,
            replacement,
        ):
            raise Denied("operation key already belongs to a different local change")
        if change.status != "preparing":
            return change
        # Each interrupted prepare is retained. A retry gets a clean worktree.
        return self.transition(change, "preparing", workspace=uuid4().hex)

    def materialize(self, change: Change) -> tuple[str, str]:
        broker = self.broker(change)
        self.current_base(change)
        broker.directory.mkdir(mode=0o700)
        broker.checkout(self.source, change.base)
        tree = broker.edit(change.base, change.path, change.expected, change.replacement)
        base_tree = broker.command("rev-parse", f"{change.base}^{{tree}}").decode().strip()
        return ("empty" if tree == base_tree else "prepared"), tree

    async def prepare(
        self,
        key: str,
        branch: str,
        path: str,
        expected: str,
        replacement: str,
        *,
        fix: dependency.Fix | None = None,
        reviewed_file_bytes: int = FILE_BYTES,
    ) -> Change:
        if key in self.preparing:
            raise Denied("the change is already being prepared")
        with preparation_slot():
            change = self.prepare_intent(
                key,
                branch,
                path,
                expected,
                replacement,
                fix=fix,
                reviewed_file_bytes=reviewed_file_bytes,
            )
            if change.status != "preparing":
                return change
            self.preparing.add(key)
            try:
                status, tree = await asyncio.to_thread(self.materialize, change)
                return self.transition(change, status, tree=tree)
            except Denied as error:
                return self.transition(change, "failed", error=str(error))
            except (OSError, UnicodeError, ValueError):
                return self.transition(
                    change, "failed", error="could not materialize the local change"
                )
            finally:
                self.preparing.discard(key)

    def dependency_fix(self, key: str) -> dependency.Fix | None:
        row = self.db.execute(
            "SELECT wheel,sha256,previous,name,version FROM dependency_fix WHERE change_id=?",
            (key,),
        ).fetchone()
        return dependency.Fix(*row) if row is not None else None

    def check_dependency_receipt(self, change: Change) -> None:
        if change.path != dependency.LOCKFILE:
            return
        fix = self.dependency_fix(change.id)
        receipt = json.loads(change.receipt or "{}")
        observed = receipt.get("dependency_observed", 0)
        if (
            fix is None
            or receipt.get("dependency_sha256") != fix.sha256
            or receipt.get("dependency_tree") != change.tree
            or type(observed) is not int
            or not 0 <= int(time.time()) - observed < APPROVAL_SECONDS
        ):
            raise Denied("dependency repair requires fresh verified evidence; validate again")

    async def validate(self, key: str) -> Change:
        change = self.get(key)
        fix = self.dependency_fix(key)
        allowed = {"prepared", "validation_failed"}
        if fix is not None:
            allowed.update(("approved", "validated"))
        if change.status not in allowed or change.tree is None:
            raise Denied("a prepared tree is required")
        if change.path == dependency.LOCKFILE and fix is None:
            raise Denied("dependency lock has no approved hash verification scope")
        self.current_base(change)
        token = uuid4().hex
        change = self.transition(change, "validating", validation=token, receipt=None, error=None)
        destination = self.broker(change).directory / f"validation-{token}"
        permit = self.validation_permit(change, token)
        receipt: dict[str, object] | None = None
        failure = None
        try:
            verified = (
                await asyncio.to_thread(dependency.verify, self.directory, fix) if fix else None
            )
            if self.get(key).version != change.version:
                return self.get(key)
            self.current_base(change)
            self.broker(change).snapshot(change.tree or "", destination)
            if verified is not None:
                dependency.stage(destination, *verified)
            permit.touch(mode=0o600, exist_ok=False)
            if verified is not None:
                sandbox.start(token, destination, permit, dependency=True)
            else:
                sandbox.start(token, destination, permit)
            receipt = dict(await sandbox.wait(token))
            if not receipt["passed"]:
                failure = "sandboxed validation failed"
            elif fix is not None:
                receipt.update(
                    dependency_sha256=fix.sha256,
                    dependency_tree=change.tree,
                    dependency_observed=int(time.time()),
                )
        except (Denied, OSError, TimeoutError, UnicodeError) as error:
            failure = str(error) if isinstance(error, Denied) else "validation could not complete"
        finally:
            self.stop_validation(change, token)
        current = self.get(key)
        if current.version != change.version:
            return current
        return self.transition(
            change,
            "validation_failed" if failure else "validated",
            receipt=json.dumps(receipt) if receipt else None,
            error=failure,
        )

    def diff(self, key: str) -> str:
        change = self.get(key)
        if not change.tree:
            raise Denied("no staged tree to inspect")
        diff = self.broker(change).command(
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-renames",
            change.base,
            change.tree,
            "--",
            change.path,
        )
        if SECRET.search(diff) or len(diff) > 32768:
            raise Denied("diff contains a likely credential or exceeds the preview limit")
        return diff.decode("utf-8", "replace")

    def approve(self, key: str, version: int, tree: str) -> Change:
        change = self.get(key)
        renewable = change.status == "approved" and (
            change.approval_policy != POLICY or (change.expires or 0) <= int(time.time())
        )
        if (
            change.version != version
            or change.tree != tree
            or (change.status != "validated" and not renewable)
        ):
            raise Denied("stale version or tree without passing validation")
        self.current_base(change)
        self.check_dependency_receipt(change)
        return self.transition(
            change,
            "approved",
            expires=int(time.time()) + APPROVAL_SECONDS,
            approval_policy=POLICY,
        )

    def validation_permit(self, change: Change, token: str) -> Path:
        return self.broker(change).directory / f"permit-{token}"

    def stop_validation(self, change: Change, token: str) -> None:
        # Revoke permission before stopping the service. A delayed start after
        # a coordinator crash then fails before it can execute repository code.
        self.validation_permit(change, token).unlink(missing_ok=True)
        sandbox.stop(token)

    def cancel(self, key: str, version: int) -> Change:
        change = self.get(key)
        if change.version != version or change.status not in {
            "prepared",
            "validating",
            "validation_failed",
            "validated",
            "approved",
        }:
            raise Denied("stale cancellation or local change cannot be cancelled")
        if change.status == "validating" and change.validation:
            self.stop_validation(change, change.validation)
        return self.transition(change, "cancelled")

    def commit(self, key: str, version: int, message: str) -> Change:
        change = self.get(key)
        if change.status == "committed":
            return change
        if change.status == "committing":
            return self.finish_commit(change)
        if (
            change.version != version
            or change.status != "approved"
            or not change.tree
            or not change.expires
            or change.expires <= int(time.time())
            or change.approval_policy != POLICY
        ):
            raise Denied("current validated tree approval required")
        if not re.fullmatch(
            r"(?:feat|fix|docs|test|refactor|chore|perf|build)(?:\([a-z0-9-]+\))?: [^\x00-\x1f]{5,90}",
            message,
        ) or SECRET.search(message.encode()):
            raise Denied("commit message must be a safe Conventional Commit subject")
        self.current_base(change)
        self.check_dependency_receipt(change)
        broker = self.broker(change)
        broker.entries(change.tree, scan=True)
        oid = broker.commit_object(
            change.tree, change.base, message, change.expires - APPROVAL_SECONDS
        )
        return self.finish_commit(self.transition(change, "committing", commit_oid=oid))

    def finish_commit(self, change: Change) -> Change:
        if not change.commit_oid:
            raise Denied("missing durable commit intent")
        broker = self.broker(change)
        if broker.original_ref != change.commit_oid:
            self.check_dependency_receipt(change)
            if (
                change.approval_policy != POLICY
                or source_head(self.source, change.branch) != change.base
            ):
                return self.transition(change, "failed", error="approved base or policy changed")
            broker.advance(change.base, change.commit_oid)
        return self.transition(change, "committed")

    def recover(self) -> None:
        rows = self.db.execute(
            "SELECT id FROM local_change WHERE status IN ('validating', 'committing')"
        ).fetchall()
        for row in rows:
            change = self.get(row[0])
            if change.status == "validating" and change.validation:
                self.stop_validation(change, change.validation)
                self.transition(change, "prepared", validation=None, error="validation interrupted")
            elif change.status == "committing":
                try:
                    self.finish_commit(change)
                except Denied as error:
                    self.transition(change, "commit_blocked", error=str(error))
