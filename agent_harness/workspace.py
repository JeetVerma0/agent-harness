"""Private state and pinned workspace paths for the offline runtime."""

from __future__ import annotations

import ctypes
import fcntl
import os
import platform
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class Denied(ValueError):
    """An invalid request or an operation refused by local policy."""


def project_directory(state: Path, project: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", project):
        raise Denied("invalid project name")
    return state / project


def private_directory(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Denied("state directory must be private and owned by the current user")


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Denied("state lock already held") from error
        yield
    finally:
        os.close(fd)


def path_parts(relative: str) -> list[str]:
    parts = relative.split("/")
    if len(parts) > 32 or any(part in {"", ".", ".."} for part in parts):
        raise Denied("path must be relative and confined to the project")
    if len(os.fsencode(relative)) > 2048 or "\x00" in relative:
        raise Denied("invalid file path")
    return parts


class OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


@contextmanager
def project_file(root_fd: int, relative: str) -> Iterator[int]:
    path_parts(relative)
    # openat2 is syscall 437 on the supported Linux x86-64 and arm64 ABIs.
    if platform.system() != "Linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise Denied("workspace path confinement is unavailable on this platform")
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    resolve_no_xdev = 0x01
    resolve_no_symlinks = 0x04
    resolve_beneath = 0x08
    how = OpenHow(
        os.O_PATH | os.O_CLOEXEC, 0, resolve_no_xdev | resolve_no_symlinks | resolve_beneath
    )
    fd: int = syscall(437, root_fd, os.fsencode(relative), ctypes.byref(how), ctypes.sizeof(how))
    if fd < 0:
        raise Denied("file unavailable within the project boundary")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Denied("path must name a project-local regular file")
        yield fd
    finally:
        os.close(fd)


def file_size(root_fd: int, relative: str) -> int:
    with project_file(root_fd, relative) as fd:
        return os.fstat(fd).st_size


def read_file(root_fd: int, relative: str, limit: int) -> bytes:
    with project_file(root_fd, relative) as proof:
        if os.fstat(proof).st_size > limit:
            raise Denied("file exceeds the scoped read limit")
        with open(f"/proc/self/fd/{proof}", "rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise Denied("file exceeds the scoped read limit")
        return data
