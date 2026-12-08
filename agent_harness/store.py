"""SQLite schema and transactional task transitions."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Literal, TypedDict, cast

from .repository_index import INDEX_SCHEMA
from .workspace import (
    Denied,
    exclusive,
    file_size,
    path_parts,
    private_directory,
    project_directory,
)

Status = Literal["pending", "approved", "running", "completed", "failed", "cancelled"]
POLICY = 1
APPROVAL_SECONDS = 600

SCHEMA = """
CREATE TABLE project (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    root TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL
);
CREATE TABLE task (
    id TEXT PRIMARY KEY, path TEXT NOT NULL, version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN
        ('pending', 'approved', 'running', 'completed', 'failed', 'cancelled')),
    approval_policy INTEGER, expires INTEGER, size INTEGER, error TEXT
);
CREATE TABLE event (
    seq INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES task(id),
    version INTEGER NOT NULL, status TEXT NOT NULL, timestamp INTEGER NOT NULL,
    UNIQUE(task, version)
);
PRAGMA user_version = 1;
"""


CHANGE_SCHEMA = """
CREATE TABLE local_change (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    branch TEXT NOT NULL,
    base TEXT NOT NULL,
    path TEXT NOT NULL,
    expected TEXT NOT NULL,
    replacement TEXT NOT NULL,
    workspace TEXT,
    tree TEXT,
    validation TEXT,
    receipt TEXT,
    expires INTEGER,
    approval_policy INTEGER,
    commit_oid TEXT,
    error TEXT
);
CREATE TABLE change_event (
    seq INTEGER PRIMARY KEY,
    change_id TEXT NOT NULL REFERENCES local_change(id),
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    UNIQUE(change_id, version)
);
PRAGMA user_version = 2;
"""


MODEL_SCHEMA = """
CREATE TABLE model_job (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    route TEXT NOT NULL,
    packet TEXT NOT NULL,
    digest TEXT NOT NULL,
    expires INTEGER,
    approval_policy INTEGER,
    result TEXT,
    error TEXT
);
CREATE TABLE model_attempt (
    job TEXT NOT NULL REFERENCES model_job(id),
    number INTEGER NOT NULL,
    charged INTEGER NOT NULL,
    thread TEXT,
    turn TEXT,
    input INTEGER,
    cached INTEGER,
    output INTEGER,
    latency_ms INTEGER,
    PRIMARY KEY(job, number)
);
CREATE TABLE model_event (
    seq INTEGER PRIMARY KEY,
    job TEXT NOT NULL REFERENCES model_job(id),
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    UNIQUE(job, version)
);
PRAGMA user_version = 3;
"""


WORKFLOW_SCHEMA = """
CREATE TABLE workflow (
    id TEXT PRIMARY KEY, manifest TEXT NOT NULL, digest TEXT NOT NULL, overlay TEXT NOT NULL,
    revision TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE workflow_node (
    workflow TEXT NOT NULL REFERENCES workflow(id), id TEXT NOT NULL,
    status TEXT NOT NULL, artifact TEXT, PRIMARY KEY(workflow,id)
);
CREATE TABLE workflow_event (
    seq INTEGER PRIMARY KEY, workflow TEXT NOT NULL REFERENCES workflow(id),
    node TEXT, status TEXT NOT NULL, timestamp INTEGER NOT NULL
);
CREATE TABLE integration (
    id TEXT PRIMARY KEY, workflow TEXT NOT NULL REFERENCES workflow(id),
    branch TEXT NOT NULL, base TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL,
    workspace TEXT NOT NULL, tree TEXT, digest TEXT, validation TEXT, receipt TEXT,
    expires INTEGER, commit_oid TEXT, error TEXT
);
CREATE TABLE integration_event (
    integration TEXT NOT NULL REFERENCES integration(id), version INTEGER NOT NULL,
    status TEXT NOT NULL, timestamp INTEGER NOT NULL, PRIMARY KEY(integration,version)
);
"""


REMOTE_SCHEMA = """
CREATE TABLE remote_effect(
    id TEXT PRIMARY KEY, version INTEGER NOT NULL, status TEXT NOT NULL, digest TEXT NOT NULL,
    repository TEXT NOT NULL, repo_id INTEGER NOT NULL, private INTEGER NOT NULL,
    checkpoint TEXT NOT NULL, base TEXT NOT NULL, commit_oid TEXT NOT NULL,
    integration TEXT NOT NULL REFERENCES integration(id), title TEXT NOT NULL, checks TEXT NOT NULL,
    expires INTEGER, policy INTEGER, pull INTEGER, error TEXT
);
CREATE TABLE remote_event(
    effect TEXT NOT NULL REFERENCES remote_effect(id), version INTEGER NOT NULL,
    status TEXT NOT NULL, timestamp INTEGER NOT NULL, PRIMARY KEY(effect,version)
);
CREATE TABLE remote_ci(
    effect TEXT PRIMARY KEY REFERENCES remote_effect(id), observed INTEGER NOT NULL, receipt TEXT NOT NULL
);
CREATE TABLE remote_issue(
    repository INTEGER NOT NULL, number INTEGER NOT NULL, status TEXT NOT NULL,
    title TEXT NOT NULL, observed INTEGER NOT NULL, PRIMARY KEY(repository,number)
);
PRAGMA user_version=5;
"""


SECURITY_SCHEMA = """
CREATE TABLE crypto_event (
    seq INTEGER PRIMARY KEY, operation TEXT NOT NULL, target TEXT NOT NULL, suite TEXT NOT NULL,
    reason TEXT, timestamp INTEGER NOT NULL
);
CREATE TABLE revoked_recipient(
    fingerprint TEXT PRIMARY KEY, timestamp INTEGER NOT NULL
);
CREATE TABLE release_report(
    integration TEXT PRIMARY KEY REFERENCES integration(id),
    commit_oid TEXT NOT NULL, policy INTEGER NOT NULL, report TEXT NOT NULL
);
PRAGMA user_version=6;
"""


ROLE_SCHEMA = """
CREATE TABLE role_settings(
    role TEXT PRIMARY KEY, route TEXT NOT NULL, tokens INTEGER NOT NULL
);
CREATE TABLE role_memory(
    role TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY(role,name)
);
CREATE TABLE role_request(
    job TEXT PRIMARY KEY REFERENCES model_job(id), role TEXT NOT NULL,
    tokens INTEGER NOT NULL, scope TEXT NOT NULL
);
PRAGMA user_version=7;
"""


DEPENDENCY_SCHEMA = """
CREATE TABLE dependency_fix (
    change_id TEXT PRIMARY KEY REFERENCES local_change(id),
    wheel TEXT NOT NULL, sha256 TEXT NOT NULL, previous TEXT NOT NULL,
    name TEXT NOT NULL, version TEXT NOT NULL
);
PRAGMA user_version=8;
"""


MODEL_PROFILE_SCHEMA = """
CREATE TABLE model_profile(role TEXT PRIMARY KEY, profile TEXT NOT NULL);
ALTER TABLE model_attempt ADD COLUMN provider_config TEXT;
PRAGMA user_version=9;
"""


class Task(TypedDict):
    id: str
    path: str
    version: int
    status: Status
    approval_policy: int | None
    expires: int | None
    size: int | None
    error: str | None


class Event(TypedDict):
    seq: int
    task: str
    version: int
    status: Status
    timestamp: int


def open_db(directory: Path) -> sqlite3.Connection:
    path = directory / "state.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    db = sqlite3.connect(path, isolation_level="IMMEDIATE")
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
            raise Denied("SQLite WAL is unavailable")
        db.execute("PRAGMA synchronous = FULL")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            try:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
            except sqlite3.Error:
                db.rollback()
                raise
            version = 1
        if version == 1:
            try:
                db.executescript("BEGIN IMMEDIATE;\n" + CHANGE_SCHEMA + "\nCOMMIT;")
            except sqlite3.Error:
                db.rollback()
                raise
            version = 2
        if version == 2:
            try:
                db.executescript("BEGIN IMMEDIATE;\n" + MODEL_SCHEMA + "\nCOMMIT;")
            except sqlite3.Error:
                db.rollback()
                raise
            version = 3
        if version == 3:
            try:
                db.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + INDEX_SCHEMA
                    + WORKFLOW_SCHEMA
                    + "\nPRAGMA user_version = 4;\nCOMMIT;"
                )
            except sqlite3.Error:
                db.rollback()
                raise
            version = 4
        if version == 4:
            try:
                db.executescript("BEGIN IMMEDIATE;\n" + REMOTE_SCHEMA + "\nCOMMIT;")
            except sqlite3.Error:
                db.rollback()
                raise
            version = 5
        if version == 5:
            try:
                db.executescript("BEGIN IMMEDIATE;\n" + SECURITY_SCHEMA + "\nCOMMIT;")
            except sqlite3.Error:
                db.rollback()
                raise
            version = 6
        if version == 6:
            db.executescript("BEGIN IMMEDIATE;\n" + ROLE_SCHEMA + "\nCOMMIT;")
            version = 7
        if version == 7:
            db.executescript("BEGIN IMMEDIATE;\n" + DEPENDENCY_SCHEMA + "\nCOMMIT;")
            version = 8
        if version == 8:
            db.executescript("BEGIN IMMEDIATE;\n" + MODEL_PROFILE_SCHEMA + "\nCOMMIT;")
        elif version != 9:
            raise Denied("unsupported state schema version")
        return db
    except BaseException:
        db.close()
        raise


def registered_root(db: sqlite3.Connection) -> tuple[Path, int, int] | None:
    row = db.execute("SELECT root, device, inode FROM project WHERE id = 1").fetchone()
    return None if row is None else (Path(row["root"]), row["device"], row["inode"])


def overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def register(
    state: Path, project: str, path: Path, *, initialize: Callable[[Path], None] | None = None
) -> None:
    directory = project_directory(state, project)
    root = path.resolve(strict=initialize is None)
    if overlaps(root, state.resolve()):
        raise Denied("project and state directories must be separate")
    with exclusive(state / "registration.lock"):
        info = root.stat() if initialize is None else None
        for entry in state.iterdir():
            if not entry.is_dir() or entry == directory:
                continue
            private_directory(entry)
            other_file = entry / "state.sqlite3"
            if not other_file.exists():
                continue
            with closing(sqlite3.connect(other_file.as_uri() + "?mode=ro", uri=True)) as other_db:
                other_db.row_factory = sqlite3.Row
                version = other_db.execute("PRAGMA user_version").fetchone()[0]
                other = registered_root(other_db) if version else None
            if other and (
                overlaps(root, other[0])
                or (info is not None and (info.st_dev, info.st_ino) == other[1:])
            ):
                raise Denied("project root overlaps an existing registration")
        private_directory(directory, create=True)
        with exclusive(directory / "coordinator.lock"), closing(open_db(directory)) as db, db:
            existing = registered_root(db)
            if initialize is not None:
                if existing is not None or path.is_symlink():
                    raise Denied("initialization requires a new project name and destination")
                initialize(root)
            fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                current = os.fstat(fd)
                identity = (root, current.st_dev, current.st_ino)
                if info is not None and (info.st_dev, info.st_ino) != identity[1:]:
                    raise Denied("project root changed during registration")
                if existing and existing != identity:
                    raise Denied("project name already registered to a different root")
                db.execute(
                    "INSERT OR IGNORE INTO project VALUES (1, ?, ?, ?)", (str(root), *identity[1:])
                )
            finally:
                os.close(fd)


class TaskStore:
    def __init__(self, db: sqlite3.Connection, root_fd: int) -> None:
        self.db = db
        self.root_fd = root_fd

    def task(self, task_id: str) -> Task:
        row = self.db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise Denied("task does not exist in this project")
        return cast(Task, dict(row))

    def events(self, after: int) -> list[Event]:
        rows = self.db.execute("SELECT * FROM event WHERE seq > ? ORDER BY seq LIMIT 100", (after,))
        return [cast(Event, dict(row)) for row in rows]

    def event(self, task_id: str, version: int, status: Status) -> None:
        self.db.execute(
            "INSERT INTO event(task, version, status, timestamp) VALUES (?, ?, ?, ?)",
            (task_id, version, status, time.time_ns()),
        )

    def submit(self, task_id: str, path: str) -> Task:
        path_parts(path)
        with self.db:
            inserted = self.db.execute(
                "INSERT INTO task(id, path, version, status) VALUES (?, ?, 1, 'pending') "
                "ON CONFLICT(id) DO NOTHING",
                (task_id, path),
            )
            if inserted.rowcount:
                self.event(task_id, 1, "pending")
            task = self.task(task_id)
            if task["path"] != path:
                raise Denied("operation key already belongs to a different request")
        return task

    def transition(
        self, task: Task, status: Status, *, size: int | None = None, error: str | None = None
    ) -> Task:
        with self.db:
            updated = self.db.execute(
                "UPDATE task SET version = version + 1, status = ?, approval_policy = ?, "
                "expires = ?, size = ?, error = ? WHERE id = ? AND version = ?",
                (
                    status,
                    POLICY if status in {"approved", "running"} else None,
                    int(time.time()) + APPROVAL_SECONDS if status == "approved" else None,
                    size,
                    error,
                    task["id"],
                    task["version"],
                ),
            )
            if updated.rowcount != 1:
                raise Denied("stale task version")
            self.event(task["id"], task["version"] + 1, status)
        return self.task(task["id"])

    def approve(self, task_id: str, version: int) -> Task:
        task = self.task(task_id)
        expiry = task["expires"]
        renewable = task["status"] == "approved" and (
            task["approval_policy"] != POLICY or expiry is None or expiry <= int(time.time())
        )
        if task["version"] != version or (task["status"] != "pending" and not renewable):
            raise Denied("stale approval or task cannot be approved")
        return self.transition(task, "approved")

    def cancel(self, task_id: str, version: int) -> Task:
        task = self.task(task_id)
        if task["version"] != version or task["status"] not in {"pending", "approved"}:
            raise Denied("stale cancellation or task cannot be cancelled")
        return self.transition(task, "cancelled")

    def run(self, task_id: str) -> Task:
        task = self.task(task_id)
        if task["status"] in {"completed", "failed"}:
            return task
        expiry = task["expires"]
        if (
            task["status"] != "approved"
            or task["approval_policy"] != POLICY
            or expiry is None
            or expiry <= int(time.time())
        ):
            raise Denied("current approval required")
        return self.finish(self.transition(task, "running"))

    def finish(self, task: Task) -> Task:
        if task["approval_policy"] != POLICY:
            return self.transition(task, "failed", error="execution policy changed")
        try:
            size = file_size(self.root_fd, task["path"])
        except Denied as error:
            return self.transition(task, "failed", error=str(error))
        return self.transition(task, "completed", size=size)

    def recover(self) -> None:
        while row := self.db.execute(
            "SELECT id FROM task WHERE status = 'running' LIMIT 1"
        ).fetchone():
            self.finish(self.task(row["id"]))
