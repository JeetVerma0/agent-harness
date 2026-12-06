"""Offline CLI and private Unix-socket coordinator."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from contextlib import closing
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import sys
from typing import TypeAlias

from .store import Event, Task, TaskStore, open_db, register, registered_root
from .workspace import Denied, exclusive, file_size, private_directory, project_directory

Reply: TypeAlias = Task | list[Event]
MAX_MESSAGE = 16384


def dispatch(store: TaskStore, request: object) -> Reply:
    if not isinstance(request, dict):
        raise Denied("invalid request")
    operation = request.get("op")
    if operation == "events":
        after = request.get("after")
        if type(after) is not int or not 0 <= after < 2**63:
            raise Denied("invalid event cursor")
        return store.events(after)
    task_id = request.get("id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", task_id):
        raise Denied("invalid operation key")
    match operation:
        case "submit":
            path = request.get("path")
            if not isinstance(path, str):
                raise Denied("invalid file path")
            return store.submit(task_id, path)
        case "show":
            return store.task(task_id)
        case "run":
            return store.run(task_id)
        case "approve" | "cancel":
            version = request.get("version")
            if type(version) is not int or not 1 <= version < 2**63:
                raise Denied("invalid task version")
            if operation == "approve":
                return store.approve(task_id, version)
            return store.cancel(task_id, version)
        case _:
            raise Denied("unknown operation")


async def handle(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, store: TaskStore
) -> None:
    try:
        try:
            async with asyncio.timeout(5):
                raw = await reader.readline()
            response = {"result": dispatch(store, json.loads(raw))}
        except Denied as error:
            response = {"error": str(error)}
        except (TimeoutError, ValueError, RecursionError):
            response = {"error": "invalid request"}
        except sqlite3.Error as error:
            print(f"state operation failed ({error.__class__.__name__})", file=sys.stderr)
            response = {"error": "state operation failed"}
        writer.write(json.dumps(response).encode() + b"\n")
        async with asyncio.timeout(5):
            await writer.drain()
    except (ConnectionError, TimeoutError):
        pass
    finally:
        writer.close()


async def serve(directory: Path) -> None:
    private_directory(directory)
    with exclusive(directory / "coordinator.lock"), closing(open_db(directory)) as db:
        project = registered_root(db)
        if project is None:
            raise Denied("project registration incomplete")
        root, device, inode = project
        root_fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(root_fd)
            if (info.st_dev, info.st_ino) != (device, inode):
                raise Denied("registered root identity changed")
            store = TaskStore(db, root_fd)
            store.recover()
            await listen(directory, store)
        finally:
            os.close(root_fd)


async def listen(directory: Path, store: TaskStore) -> None:
    socket_path = directory / "control.sock"
    socket_path.unlink(missing_ok=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        server = await asyncio.start_unix_server(
            lambda reader, writer: handle(reader, writer, store),
            path=socket_path, limit=MAX_MESSAGE,
        )
        async with server:
            socket_path.chmod(0o600)
            print("ready", flush=True)
            await stop.wait()
    finally:
        socket_path.unlink(missing_ok=True)


async def request(directory: Path, payload: dict[str, str | int]) -> object:
    private_directory(directory)
    async with asyncio.timeout(10):
        reader, writer = await asyncio.open_unix_connection(directory / "control.sock", limit=1 << 20)
        try:
            writer.write(json.dumps(payload).encode() + b"\n")
            await writer.drain()
            response = json.loads(await reader.readline())
            if "error" in response:
                raise Denied(response["error"])
            return response["result"]
        finally:
            writer.close()
            await writer.wait_closed()


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--state", type=Path, default=Path.home() / ".agent-harness")
    cli.add_argument("--project")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor")
    commands.add_parser("register").add_argument("root", type=Path)
    commands.add_parser("serve")
    commands.add_parser("events").add_argument("--after", type=int, default=0)
    for name in ("submit", "show", "approve", "run", "cancel"):
        command = commands.add_parser(name)
        command.add_argument("id")
        if name == "submit":
            command.add_argument("path")
        if name in {"approve", "cancel"}:
            command.add_argument("version", type=int)
    return cli


def doctor(state: Path) -> dict[str, str | bool]:
    if state.exists():
        private_directory(state)
    directory = Path(__file__).resolve().parent
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        file_size(fd, Path(__file__).name)
    finally:
        os.close(fd)
    with socket.socket(socket.AF_UNIX):
        pass
    return {
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "openat2": True,
        "unix_socket": True,
        "state": str(state),
        "state_exists": state.exists(),
        "max_project_name_fits_socket": len(os.fsencode(
            state / ("p" * 32) / "control.sock"
        )) <= 107,
    }


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        if args.command == "doctor":
            if args.project is not None:
                raise Denied("doctor takes no project")
            print(json.dumps(doctor(args.state.absolute())))
            return 0
        if args.project is None:
            raise Denied("--project is required")
        state = args.state.absolute()
        directory = project_directory(state, args.project)
        if len(os.fsencode(directory / "control.sock")) > 107:
            raise Denied("state path is too long for the Unix socket")
        private_directory(state, create=args.command == "register")
        if args.command == "register":
            register(state, args.project, args.root)
        elif args.command == "serve":
            asyncio.run(serve(directory))
        else:
            payload: dict[str, str | int] = {"op": args.command}
            for key in ("id", "path", "version", "after"):
                if hasattr(args, key):
                    payload[key] = getattr(args, key)
            print(json.dumps(asyncio.run(request(directory, payload))))
        return 0
    except (OSError, Denied, sqlite3.Error, TimeoutError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
