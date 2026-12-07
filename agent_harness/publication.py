"""Check staged or outgoing Git objects without printing matched data."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable

from agent_harness.sensitive import SECRET, private_path

OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
SAFE_IDENTITY = re.compile(rb"(?:@users\.noreply\.github\.com|<local@agent-harness\.invalid)> ")
Reader = Callable[..., bytes]


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )


def check_object(kind: str, oid: str, read: Reader = git) -> bytes:
    if int(read("cat-file", "-s", oid)) > 8 * 1024**2:
        raise ValueError(f"Git object exceeds scan limit: {oid}")
    contents = read("cat-file", kind, oid)
    if SECRET.search(contents):
        raise ValueError(f"credential pattern in {kind} {oid}")
    return contents


def check_tree(tree: str, scanned: set[str], read: Reader = git) -> None:
    for item in read("ls-tree", "-rz", "--full-tree", tree).split(b"\0"):
        if not item:
            continue
        header, path = item.split(b"\t", 1)
        _, kind, oid = header.decode("ascii").split()
        if private_path(path):
            raise ValueError(f"private path in tree {tree}")
        if kind == "blob" and oid not in scanned:
            check_object("blob", oid, read)
            scanned.add(oid)


def check_history(tips: list[str], read: Reader = git, *, public: bool = True) -> None:
    if not tips:
        return
    if not all(OID.fullmatch(tip) for tip in tips):
        raise ValueError("invalid commit object ID")
    if read("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("complete history required for publication")
    scanned: set[str] = set()
    trees: set[str] = set()
    revisions = read("rev-list", "--max-count=10001", *tips).decode("ascii").splitlines()
    if len(revisions) > 10_000:
        raise ValueError("history exceeds scan limit")
    for oid in revisions:
        contents = check_object("commit", oid, read)
        headers = contents.split(b"\n\n", 1)[0].splitlines()
        identities = [line for line in headers if line.startswith((b"author ", b"committer "))]
        if public and (
            len(identities) != 2
            or any(not SAFE_IDENTITY.search(identity) for identity in identities)
        ):
            raise ValueError(f"non-noreply identity in commit {oid}")
        tree = headers[0].removeprefix(b"tree ").decode("ascii")
        if tree not in trees:
            check_tree(tree, scanned, read)
            trees.add(tree)


def main(args: list[str]) -> None:
    match args:
        case ["staged"]:
            check_tree(git("write-tree").decode("ascii").strip(), set())
        case ["history", *tips] if tips:
            check_history(tips)
        case ["push"]:
            tips = []
            for line in sys.stdin:
                _, local_oid, remote_ref, _ = line.split()
                if set(local_oid) == {"0"}:
                    continue
                if not remote_ref.startswith("refs/heads/"):
                    raise ValueError("publication guard expects branch refs")
                tips.append(local_oid)
            check_history(tips)
        case _:
            raise ValueError("expected staged, history COMMIT, or push")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"Publication guard rejected Git operation: {error}", file=sys.stderr)
        raise SystemExit(1) from error
