"""Local Git broker operating on private repository metadata."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryFile

from .sensitive import SECRET, private_path
from .workspace import Denied, exclusive, path_parts, private_directory

MAX_PACK = 64 * 1024**2
MAX_TREE = 16 * 1024**2
MAX_BLOB = 1024**2
TASK_REF = "refs/heads/task"
GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_AUTHOR_NAME": "Agent Harness",
    "GIT_AUTHOR_EMAIL": "local@agent-harness.invalid",
    "GIT_COMMITTER_NAME": "Agent Harness",
    "GIT_COMMITTER_EMAIL": "local@agent-harness.invalid",
}
OID = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")


@contextmanager
def preparation_slot() -> Iterator[None]:
    runtime = Path(f"/run/user/{os.getuid()}")
    private_directory(runtime)
    with ExitStack() as locks:
        for number in range(2):
            try:
                locks.enter_context(exclusive(runtime / f"agent-harness-git-{number}.lock"))
                break
            except Denied:
                continue
        else:
            raise Denied("both Git preparation slots are busy")
        yield


def git_args(*args: str) -> list[str]:
    return [
        "/usr/bin/git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "gc.auto=0",
        "-c",
        "protocol.allow=never",
        *args,
    ]


def git(*args: str, data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    try:
        return subprocess.run(
            git_args(*args),
            cwd="/",
            env=GIT_ENV | (env or {}),
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise Denied("Git operation rejected the input or exceeded its deadline") from error


def source_head(source: Path, branch: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_-]{0,100}", branch):
        raise Denied("invalid source branch")
    metadata = source / ".git"
    if metadata.is_symlink() or not metadata.is_dir() or (metadata / "commondir").exists():
        raise Denied("source must have its own regular Git metadata directory")
    ref = f"refs/heads/{branch}"
    git("check-ref-format", ref)
    result = git("--git-dir", str(metadata), "rev-parse", "--verify", ref).decode().strip()
    if not OID.fullmatch(result):
        raise Denied("source branch has no usable base commit")
    return result


def change_path(path: str) -> None:
    parts = path_parts(path)
    if (
        private_path(os.fsencode(path))
        or any(part.lower() in {".git", ".gitmodules", ".gitattributes"} for part in parts)
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
    ):
        raise Denied("path excluded from local change workspace")


def check_object_store(objects: Path) -> None:
    if objects.is_symlink() or not objects.is_dir():
        raise Denied("source object store uses unsupported indirection")
    device = objects.stat().st_dev
    count = 0
    pending = [objects]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as children:
            for entry in children:
                count += 1
                if count > 100_000:
                    raise Denied("source object store exceeds the import entry limit")
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device or (
                    directory == objects / "info"
                    and entry.name in {"alternates", "http-alternates"}
                ):
                    raise Denied("source object store uses unsupported indirection")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise Denied("source object store contains an indirect or special file")


class Broker:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.metadata = directory / "repository.git"
        self.worktree = directory / "worktree"

    def command(self, *args: str, data: bytes | None = None) -> bytes:
        return git("--git-dir", str(self.metadata), *args, data=data)

    def checkout(self, source: Path, base: str) -> None:
        objects = source / ".git" / "objects"
        check_object_store(objects)
        if not OID.fullmatch(base):
            raise Denied("invalid base commit")
        object_format = "sha1" if len(base) == 40 else "sha256"
        git("init", "--bare", "--template=", f"--object-format={object_format}", str(self.metadata))
        transfer_pack(self.metadata, self.metadata, self.directory, base, alternate=objects)
        self.entries(base, scan=False)
        self.command("update-ref", TASK_REF, base, "0" * len(base))
        self.command("worktree", "add", str(self.worktree), "task")

    def entries(self, tree: str, *, scan: bool) -> list[tuple[str, str, bytes]]:
        records = self.command("ls-tree", "-rz", "--full-tree", tree).split(b"\0")
        if len(records) > 2001:
            raise Denied("candidate contains too many entries")
        files = []
        size = 0
        for record in records[:-1]:
            header, raw_path = record.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            path = raw_path.decode("utf-8")
            change_path(path)
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise Denied("candidate contains a symlink, submodule or unsupported file mode")
            length = int(self.command("cat-file", "-s", oid))
            size += length
            if length > MAX_BLOB or size > MAX_TREE:
                raise Denied("candidate exceeds the file or tree size limit")
            data = self.command("cat-file", "blob", oid) if scan else b""
            if SECRET.search(data):
                raise Denied("candidate contains a likely credential")
            files.append((path, oid, data))
        return files

    @cached_property
    def original_ref(self) -> str:
        return self.command("rev-parse", "--verify", TASK_REF).decode().strip()

    def edit(self, base: str, path: str, expected: str, replacement: str) -> str:
        return self.combine(base, [(path, expected, replacement)], allow_empty=True)

    def combine(
        self, base: str, replacements: list[tuple[str, str, str]], *, allow_empty: bool = False
    ) -> str:
        originals = {name: oid for name, oid, _ in self.entries(base, scan=False)}
        paths = [path for path, _, _ in replacements]
        if len(set(paths)) != len(paths):
            raise Denied("candidate patches overlap")
        for path, expected, replacement in replacements:
            change_path(path)
            if originals.get(path, "0" * len(base)) != expected:
                raise Denied("expected blob does not match the base")
            target = self.worktree.joinpath(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(replacement, encoding="utf-8", newline="")
        git("-C", str(self.worktree), "--literal-pathspecs", "add", "--", *paths)
        tree = git("-C", str(self.worktree), "write-tree").decode().strip()
        changed = self.command(
            "diff-tree", "-r", "-z", "--no-commit-id", "--name-only", f"{base}^{{tree}}", tree
        ).split(b"\0")[:-1]
        if set(changed) != {os.fsencode(path) for path in paths} and (changed or not allow_empty):
            raise Denied("candidate diff does not match the approved paths")
        return tree

    def snapshot(self, tree: str, destination: Path) -> None:
        destination.mkdir(mode=0o700)
        files = self.entries(tree, scan=True)
        if not any(path == "validate.py" for path, _, _ in files):
            raise Denied("candidate requires a tracked validate.py")
        for path, _, data in files:
            target = destination / path
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(data)

    def commit_object(self, tree: str, base: str, message: str, timestamp: int) -> str:
        dates = {
            "GIT_AUTHOR_DATE": f"@{timestamp} +0000",
            "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
        }
        return (
            git(
                "--git-dir",
                str(self.metadata),
                "commit-tree",
                tree,
                "-p",
                base,
                data=(message + "\n").encode(),
                env=dates,
            )
            .decode()
            .strip()
        )

    def advance(self, base: str, commit: str) -> None:
        if self.original_ref != commit:
            self.command("update-ref", TASK_REF, commit, base)


def transfer_pack(
    source: Path,
    destination: Path,
    workspace: Path,
    revision: str,
    *,
    alternate: Path | None = None,
    exclude: str | None = None,
) -> None:
    if not OID.fullmatch(revision) or (exclude and not OID.fullmatch(exclude)):
        raise Denied("invalid pack revision")
    data = revision + "\n" + (f"^{exclude}\n" if exclude else "")
    environment = GIT_ENV.copy()
    if alternate is not None:
        environment["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(alternate)
    try:
        with TemporaryFile(dir=workspace) as pack:
            subprocess.run(
                [
                    "/usr/bin/prlimit",
                    f"--fsize={MAX_PACK}",
                    "--",
                    *git_args("--git-dir", str(source), "pack-objects", "--stdout", "--revs"),
                ],
                cwd="/",
                input=data.encode(),
                stdout=pack,
                stderr=subprocess.DEVNULL,
                env=environment,
                check=True,
                timeout=30,
            )
            pack.seek(0)
            subprocess.run(
                git_args("--git-dir", str(destination), "index-pack", "--stdin", "--strict"),
                cwd="/",
                stdin=pack,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=GIT_ENV,
                check=True,
                timeout=30,
            )
    except (OSError, subprocess.SubprocessError) as error:
        raise Denied("Git pack transfer failed or exceeded its bounds") from error


def inactive_target(source: Path, branch: str, expected: str) -> None:
    if source_head(source, branch) != expected:
        raise Denied("integration target moved")
    ref = os.fsencode(f"branch refs/heads/{branch}")
    records = git("-C", str(source), "worktree", "list", "--porcelain", "-z").split(b"\0")
    if ref in records:
        raise Denied("integration target is checked out in a worktree")


def publish_candidate(broker: Broker, source: Path, branch: str, base: str, commit: str) -> None:
    inactive_target(source, branch, base)
    target = source / ".git"
    check_object_store(target / "objects")
    transfer_pack(broker.metadata, target, broker.directory, commit, exclude=base)
    inactive_target(source, branch, base)
    git("--git-dir", str(target), "update-ref", f"refs/heads/{branch}", commit, base)
