"""Own the coordinator processes started from the local dashboard."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .engineering import initialize
from .store import register
from .workspace import Denied, private_directory, project_directory


class Projects:
    def __init__(self, state: Path) -> None:
        self.state = state
        self.children: dict[str, subprocess.Popen[bytes]] = {}
        self.lock = threading.Lock()

    def manage(self, name: str, payload: dict[str, str | int]) -> dict[str, str]:
        with self.lock:
            directory = project_directory(self.state, name)
            operation = payload["op"]
            if operation in {"project-create", "project-register"}:
                value = payload.get("path")
                if not isinstance(value, str) or not value.strip() or "\0" in value:
                    raise Denied("Enter an absolute project directory")
                source = Path(value.strip()).expanduser()
                if not source.is_absolute():
                    raise Denied("Enter an absolute project directory")
                register(
                    self.state,
                    name,
                    source,
                    initialize=initialize if operation == "project-create" else None,
                )
            elif operation != "project-open":
                raise Denied("unknown project operation")
            private_directory(directory)
            if running(directory):
                return {"project": name, "status": "running"}
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "agent_harness",
                    "--state",
                    str(self.state),
                    "--project",
                    name,
                    "serve",
                    "--auto-codex",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.children[name] = child
            for _ in range(100):
                if running(directory):
                    return {"project": name, "status": "running"}
                if child.poll() is not None:
                    break
                time.sleep(0.05)
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)
            raise Denied(
                "Could not start this coordinator. Run doctor and check the project registration."
            )

    def close(self) -> None:
        with self.lock:
            for child in self.children.values():
                if child.poll() is None:
                    child.terminate()
            for child in self.children.values():
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def running(directory: Path) -> bool:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(0.1)
            client.connect(str(directory / "control.sock"))
        return True
    except OSError:
        return False
