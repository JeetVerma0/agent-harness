"""Check staged or outgoing Git objects without printing matched data."""

from __future__ import annotations

import os
import re
import subprocess
import sys

from agent_harness.sensitive import SECRET, private_path

OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
NOREPLY = re.compile(rb"@users\.noreply\.github\.com> ")


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )


def check_object(kind: str, oid: str) -> bytes:
    contents = git("cat-file", kind, oid)
    if SECRET.search(contents):
        raise ValueError(f"credential pattern in {kind} {oid}")
    return contents


def check_tree(tree: str, scanned: set[str]) -> None:
    for item in git("ls-tree", "-rz", "--full-tree", tree).split(b"\0"):
        if not item:
            continue
        header, path = item.split(b"\t", 1)
        _, kind, oid = header.decode("ascii").split()
        if private_path(path):
            raise ValueError(f"private path in tree {tree}")
        if kind == "blob" and oid not in scanned:
            check_object("blob", oid)
            scanned.add(oid)


def check_history(tips: list[str]) -> None:
    if not tips:
        return
    if not all(OID.fullmatch(tip) for tip in tips):
        raise ValueError("invalid commit object ID")
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("complete history required for publication")
    scanned: set[str] = set()
    trees: set[str] = set()
    for oid in git("rev-list", *tips).decode("ascii").splitlines():
        contents = check_object("commit", oid)
        headers = contents.split(b"\n\n", 1)[0].splitlines()
        identities = [line for line in headers if line.startswith((b"author ", b"committer "))]
        if len(identities) != 2 or any(not NOREPLY.search(identity) for identity in identities):
            raise ValueError(f"non-noreply identity in commit {oid}")
        tree = headers[0].removeprefix(b"tree ").decode("ascii")
        if tree not in trees:
            check_tree(tree, scanned)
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
