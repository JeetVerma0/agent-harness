"""GitHub checkpoint and draft PR broker with durable mutation intent."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Protocol, TypedDict, cast
from urllib.parse import quote, urlencode

from .git_change import GIT_ENV, OID, Broker, git_args
from .integration import Integration
from .publication import check_history
from .sensitive import SECRET
from .store import APPROVAL_SECONDS
from .workflow import key
from .workspace import Denied, exclusive, private_directory

REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")
CHECK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. /:-]{0,79}")
POLICY = 1
CREATE_ONLY = """#!/bin/sh
IFS=' ' read -r local_ref local_oid remote_ref remote_oid || exit 1
test "$local_oid" = "$AH_EXPECTED_COMMIT" || exit 1
test "$remote_ref" = "$AH_EXPECTED_REF" || exit 1
case "$remote_oid" in
    ""|*[!0]*) exit 1 ;;
esac
if read -r extra; then exit 1; fi
"""


class Github(Protocol):
    repo: str

    def metadata(self) -> tuple[int, bool]: ...
    def head(self, branch: str) -> str | None: ...
    def protected(self, branch: str) -> bool: ...
    def push(self, broker: Broker, branch: str, commit: str) -> None: ...
    def pulls(self, branch: str, base: str) -> list[dict[str, Any]]: ...
    def draft(self, title: str, branch: str, base: str) -> dict[str, Any]: ...
    def checks(self, commit: str) -> list[dict[str, Any]]: ...
    def issue(self, number: int) -> dict[str, Any]: ...


def validate_repo(value: str) -> str:
    if not REPO.fullmatch(value) or value.split("/", 1)[1] in {".", ".."} or value.endswith(".git"):
        raise Denied("expected an explicit github.com owner/repository")
    return value


class GithubCLI:
    def __init__(self, repo: str) -> None:
        self.repo = validate_repo(repo)
        self.environment = (
            GIT_ENV
            | {
                name: os.environ[name]
                for name in (
                    "HOME",
                    "XDG_RUNTIME_DIR",
                    "XDG_CONFIG_HOME",
                    "DBUS_SESSION_BUS_ADDRESS",
                )
                if name in os.environ
            }
            | {"GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}
        )

    def command(
        self, args: list[str], *, allow_missing: bool = False, env: dict[str, str] | None = None
    ) -> bytes | None:
        try:
            result = subprocess.run(
                args,
                cwd="/",
                env=self.environment | (env or {}),
                capture_output=True,
                timeout=25,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise Denied("GitHub broker request timed out or was unavailable") from error
        if result.returncode:
            if allow_missing and result.returncode == 2:
                return None
            raise Denied("GitHub broker request failed or its outcome is uncertain")
        if len(result.stdout) > 2 * 1024**2:
            raise Denied("GitHub response exceeded its bound")
        return result.stdout

    def api(self, endpoint: str, *args: str) -> Any:
        raw = self.command(
            [
                "/usr/bin/gh",
                "api",
                "--hostname",
                "github.com",
                "-H",
                "Accept: application/vnd.github+json",
                f"repos/{self.repo}/{endpoint}".rstrip("/"),
                *args,
            ]
        )
        if raw is None:
            raise Denied("GitHub response unavailable")
        try:
            return json.loads(raw)
        except ValueError as error:
            raise Denied("GitHub response was not valid JSON") from error

    def metadata(self) -> tuple[int, bool]:
        value = self.api("")
        if (
            not isinstance(value, dict)
            or str(value.get("full_name", "")).lower() != self.repo.lower()
            or type(value.get("id")) is not int
            or type(value.get("private")) is not bool
        ):
            raise Denied("GitHub repository identity did not match")
        return cast(int, value["id"]), cast(bool, value["private"])

    def protected(self, branch: str) -> bool:
        page = self.api(f"branches/{quote(branch, safe='')}")
        return (
            isinstance(page, dict) and page.get("name") == branch and page.get("protected") is True
        )

    def git_network(self, *args: str) -> list[str]:
        return git_args(
            "-c",
            "protocol.https.allow=always",
            "-c",
            "http.followRedirects=false",
            "-c",
            "credential.helper=",
            "-c",
            "credential.https://github.com.helper=!/usr/bin/gh auth git-credential",
            *args,
        )

    def head(self, branch: str) -> str | None:
        raw = self.command(
            self.git_network(
                "ls-remote",
                "--exit-code",
                f"https://github.com/{self.repo}.git",
                f"refs/heads/{branch}",
            ),
            allow_missing=True,
        )
        if raw is None:
            return None
        row = raw.decode("ascii").strip().split("\t")
        if len(row) != 2 or not OID.fullmatch(row[0]) or row[1] != f"refs/heads/{branch}":
            raise Denied("remote ref response did not match the authorized branch")
        return row[0]

    def push(self, broker: Broker, branch: str, commit: str) -> None:
        ref = f"refs/heads/{branch}"
        with TemporaryDirectory(prefix="remote-hook-", dir=broker.directory) as root:
            hook = Path(root) / "pre-push"
            hook.write_text(CREATE_ONLY)
            hook.chmod(0o700)
            self.command(
                self.git_network(
                    "--git-dir",
                    str(broker.metadata),
                    "-c",
                    f"core.hooksPath={root}",
                    "push",
                    "--porcelain",
                    f"https://github.com/{self.repo}.git",
                    f"{commit}:{ref}",
                ),
                env={"AH_EXPECTED_COMMIT": commit, "AH_EXPECTED_REF": ref},
            )

    def pulls(self, branch: str, base: str) -> list[dict[str, Any]]:
        owner = self.repo.split("/", 1)[0]
        query = urlencode(
            {"head": f"{owner}:{branch}", "base": base, "state": "all", "per_page": 100}
        )
        result = self.api(f"pulls?{query}")
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise Denied("invalid GitHub pull request list")
        return cast(list[dict[str, Any]], result)

    def draft(self, title: str, branch: str, base: str) -> dict[str, Any]:
        result = self.api(
            "pulls",
            "-X",
            "POST",
            "-f",
            f"title={title}",
            "-f",
            f"head={branch}",
            "-f",
            f"base={base}",
            "-F",
            "draft=true",
            "-f",
            "body=Validated candidate from Agent Harness. Review before integration.",
        )
        if not isinstance(result, dict):
            raise Denied("invalid GitHub pull request receipt")
        return cast(dict[str, Any], result)

    def checks(self, commit: str) -> list[dict[str, Any]]:
        result = self.api(f"commits/{commit}/check-runs?per_page=100&filter=latest")
        if not isinstance(result, dict) or type(result.get("total_count")) is not int:
            raise Denied("invalid GitHub check response")
        checks = result.get("check_runs")
        if (
            not isinstance(checks, list)
            or result["total_count"] != len(checks)
            or not all(isinstance(item, dict) for item in checks)
        ):
            raise Denied("incomplete GitHub check response")
        return cast(list[dict[str, Any]], checks)

    def issue(self, number: int) -> dict[str, Any]:
        result = self.api(f"issues/{number}")
        if (
            not isinstance(result, dict)
            or result.get("number") != number
            or "pull_request" in result
        ):
            raise Denied("GitHub issue identity did not match")
        return cast(dict[str, Any], result)


def checked_checks(
    items: list[dict[str, Any]], commit: str, names: list[str], now: int
) -> list[dict[str, str]]:
    accepted = []
    for required in names:
        matches = [record for record in items if record.get("name") == required]
        if len(matches) != 1:
            raise Denied("required CI check is absent or ambiguous")
        check = matches[0]
        completed = check.get("completed_at")
        if (
            check.get("head_sha") != commit
            or check.get("status") != "completed"
            or check.get("conclusion") != "success"
            or not isinstance(completed, str)
        ):
            raise Denied("required CI check is stale, unfinished or failed")
        try:
            timestamp = datetime.fromisoformat(completed.replace("Z", "+00:00"))
            if (
                timestamp.tzinfo is None
                or not 0 <= now - int(timestamp.astimezone(timezone.utc).timestamp()) <= 86400
            ):
                raise ValueError
        except (ValueError, OverflowError) as error:
            raise Denied("required CI check is stale") from error
        accepted.append({"name": required, "head": commit, "completed_at": completed})
    return accepted


class RemoteView(TypedDict):
    id: str
    status: str
    version: int
    digest: str
    repository: str
    checkpoint: str
    base: str
    commit: str
    pull: int | None
    error: str | None
    title: str
    checks: list[str]
    private: bool


class RemoteEffects:
    def __init__(
        self, db: sqlite3.Connection, integration: Integration, client: Github | None
    ) -> None:
        self.db = db
        self.integration = integration
        self.client = client

    def service(self) -> Github:
        if self.client is None:
            raise Denied("no authorized GitHub repository is configured")
        return self.client

    def row(self, identifier: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM remote_effect WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise Denied("remote operation does not exist")
        return cast(sqlite3.Row, row)

    def view(self, identifier: str) -> RemoteView:
        row = self.row(identifier)
        view = {name: row[name] for name in RemoteView.__required_keys__ if name != "commit"}
        view["commit"] = row["commit_oid"]
        view["checks"] = json.loads(row["checks"])
        view["private"] = bool(row["private"])
        return cast(RemoteView, view)

    def update(self, row: sqlite3.Row, state: str, **values: int | str | None) -> None:
        fields = "".join(f", {name}=?" for name in values)
        with self.db:
            updated = self.db.execute(
                f"UPDATE remote_effect SET version=version+1,status=?{fields} WHERE id=? AND version=?",
                (state, *values.values(), row["id"], row["version"]),
            )
            if updated.rowcount != 1:
                raise Denied("remote operation version changed")
            self.event(row["id"], row["version"] + 1, state)

    def event(self, identifier: str, version: int, status: str) -> None:
        self.db.execute(
            "INSERT INTO remote_event VALUES(?,?,?,?)",
            (identifier, version, status, time.time_ns()),
        )

    def verify_repo(self, row: sqlite3.Row) -> Github:
        service = self.service()
        if service.repo.lower() != row["repository"].lower():
            raise Denied("configured GitHub repository changed")
        repo_id, private = service.metadata()
        if repo_id != row["repo_id"] or private != bool(row["private"]):
            raise Denied("GitHub repository identity or visibility changed")
        return service

    def propose(
        self, identifier: str, integration: str, base: str, title: str, names: list[str]
    ) -> RemoteView:
        key(identifier)
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9/_-]{0,100}", base)
            or not 5 <= len(title) <= 100
            or any(ord(char) < 32 for char in title)
            or SECRET.search(title.encode())
            or not 1 <= len(names) <= 10
            or len(set(names)) != len(names)
            or not all(CHECK.fullmatch(item) for item in names)
        ):
            raise Denied("invalid draft title, base or required CI check names")
        candidate = self.integration.row(integration)
        if candidate["status"] != "integrated" or not candidate["commit_oid"]:
            raise Denied("a validated integrated commit is required")
        service = self.service()
        identity, private = service.metadata()
        if not service.protected(base):
            raise Denied("GitHub base branch requires protection")
        if service.head(base) != candidate["base"]:
            raise Denied("remote base differs from the validated parent")
        commit = candidate["commit_oid"]
        checkpoint = f"agent-harness/checkpoint/{identifier}-{commit[:12]}"
        digest = hashlib.sha256(
            json.dumps(
                [POLICY, identity, private, service.repo, checkpoint, base, commit, title, names]
            ).encode()
        ).hexdigest()
        with self.db:
            insert = self.db.execute(
                "INSERT OR IGNORE INTO remote_effect(id,version,status,digest,repository,repo_id,private,"
                "checkpoint,base,commit_oid,integration,title,checks) VALUES(?,1,'proposed',?,?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    digest,
                    service.repo,
                    identity,
                    int(private),
                    checkpoint,
                    base,
                    commit,
                    integration,
                    title,
                    json.dumps(names),
                ),
            )
            if insert.rowcount:
                self.event(identifier, 1, "proposed")
            elif self.row(identifier)["digest"] != digest:
                raise Denied("remote operation key already binds another effect")
        return self.view(identifier)

    def approve(self, name: str, version: int, digest: str) -> RemoteView:
        row = self.row(name)
        if (
            row["version"] != version
            or row["status"] not in {"proposed", "approved", "push_intent", "pushed", "pr_intent"}
            or row["digest"] != digest
        ):
            raise Denied("current remote scope approval required")
        self.update(
            row,
            "approved" if row["status"] == "proposed" else row["status"],
            expires=int(time.time()) + APPROVAL_SECONDS,
            policy=POLICY,
        )
        return self.view(name)

    def pull_receipt(self, row: sqlite3.Row, pull: dict[str, Any]) -> int:
        head, base, number = pull.get("head"), pull.get("base"), pull.get("number")
        if (
            not isinstance(head, dict)
            or not isinstance(base, dict)
            or type(number) is not int
            or number < 1
            or head.get("ref") != row["checkpoint"]
            or head.get("sha") != row["commit_oid"]
            or base.get("ref") != row["base"]
            or base.get("sha") != self.integration.row(row["integration"])["base"]
            or pull.get("state") != "open"
            or pull.get("draft") is not True
            or not isinstance(head.get("repo"), dict)
            or head["repo"].get("id") != row["repo_id"]
            or not isinstance(base.get("repo"), dict)
            or base["repo"].get("id") != row["repo_id"]
        ):
            raise Denied("pull request receipt does not match the authorized draft")
        return number

    def publish(self, name: str, version: int) -> RemoteView:
        row = self.row(name)
        if row["status"] == "published":
            return self.view(name)
        if row["version"] != version or row["status"] not in {
            "approved",
            "push_intent",
            "pushed",
            "pr_intent",
        }:
            raise Denied("remote mutation is unapproved or stale")
        if row["policy"] != POLICY or (row["expires"] or 0) <= int(time.time()):
            raise Denied("remote approval expired")
        lock = Path(f"/run/user/{os.getuid()}")
        private_directory(lock)
        with exclusive(lock / f"agent-harness-github-{row['repo_id']}.lock"):
            service = self.verify_repo(row)
            candidate = self.integration.row(row["integration"])
            if candidate["commit_oid"] != row["commit_oid"] or candidate["status"] != "integrated":
                raise Denied("validated candidate changed")
            if not service.protected(row["base"]):
                raise Denied("GitHub base branch requires protection")
            if service.head(row["base"]) != candidate["base"]:
                raise Denied("remote base changed before publication")
            if row["status"] == "approved":
                broker = self.integration.broker(candidate)
                try:
                    check_history(
                        [row["commit_oid"]], broker.command, public=not bool(row["private"])
                    )
                except ValueError as error:
                    raise Denied("outgoing Git history failed the sensitive-data policy") from error
                self.update(row, "push_intent")
                row = self.row(name)
            if row["status"] == "push_intent":
                existing = service.head(row["checkpoint"])
                if existing is None:
                    service.push(
                        self.integration.broker(candidate), row["checkpoint"], row["commit_oid"]
                    )
                    existing = service.head(row["checkpoint"])
                if existing != row["commit_oid"]:
                    raise Denied("checkpoint branch does not contain the authorized commit")
                self.update(row, "pushed")
                row = self.row(name)
            if service.head(row["checkpoint"]) != row["commit_oid"]:
                raise Denied("checkpoint ref moved before draft creation")
            pulls = service.pulls(row["checkpoint"], row["base"])
            if len(pulls) > 1:
                raise Denied("more than one matching pull request exists")
            if pulls:
                pull = pulls[0]
            elif row["status"] == "pushed":
                self.update(row, "pr_intent")
                row = self.row(name)
                pull = service.draft(row["title"], row["checkpoint"], row["base"])
            else:
                raise Denied("draft creation outcome is uncertain; retry reconciliation only")
            number = self.pull_receipt(row, pull)
            self.update(row, "published", pull=number, error=None)
        return self.view(name)

    def reconcile(self, name: str) -> RemoteView:
        row = self.row(name)
        if row["status"] not in {"push_intent", "pushed", "pr_intent"}:
            return self.view(name)
        service = self.verify_repo(row)
        observed = service.head(row["checkpoint"])
        if observed is None:
            return self.view(name)
        if observed != row["commit_oid"]:
            raise Denied("checkpoint ref differs from the authorized commit")
        if row["status"] == "push_intent":
            self.update(row, "pushed")
            row = self.row(name)
        pulls = service.pulls(row["checkpoint"], row["base"])
        if len(pulls) > 1:
            raise Denied("more than one matching pull request exists")
        if pulls:
            self.update(row, "published", pull=self.pull_receipt(row, pulls[0]))
        return self.view(name)

    def sync_ci(self, name: str) -> dict[str, object]:
        row = self.row(name)
        if row["status"] != "published":
            raise Denied("a published draft is required")
        service = self.verify_repo(row)
        candidate = self.integration.row(row["integration"])
        if (
            service.head(row["base"]) != candidate["base"]
            or service.head(row["checkpoint"]) != row["commit_oid"]
        ):
            raise Denied("remote base or checkpoint changed")
        matches = service.pulls(row["checkpoint"], row["base"])
        if len(matches) != 1 or self.pull_receipt(row, matches[0]) != row["pull"]:
            raise Denied("remote draft changed")
        observed = int(time.time())
        receipt = checked_checks(
            service.checks(row["commit_oid"]),
            row["commit_oid"],
            json.loads(row["checks"]),
            observed,
        )
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO remote_ci VALUES(?,?,?)",
                (name, observed, json.dumps(receipt)),
            )
        return {"commit": row["commit_oid"], "checked_at": observed, "checks": receipt}

    def sync_issue(self, number: int) -> dict[str, object]:
        if not 1 <= number <= 2**31 - 1:
            raise Denied("invalid issue number")
        service = self.service()
        identity, _ = service.metadata()
        issue = service.issue(number)
        state, title = issue.get("state"), issue.get("title")
        if state not in {"open", "closed"} or not isinstance(title, str) or len(title) > 256:
            raise Denied("invalid GitHub issue fields")
        if SECRET.search(title.encode()):
            title = "[redacted]"
        observed = int(time.time())
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO remote_issue VALUES(?,?,?,?,?)",
                (identity, number, state, title, observed),
            )
        return {"number": number, "state": state, "title": title, "checked_at": observed}
