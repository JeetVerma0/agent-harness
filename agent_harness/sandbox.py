"""Run the fixed Python validation entry point in a bounded user service."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path
from typing import TypedDict

from .workspace import Denied

MEMORY = 2 * 1024**3
TEMP = 5 * 1024**3
TASKS = 64
CPU = 400
RUNTIME = 60

# This trusted program runs in the new cgroup before Bubblewrap starts the
# repository program. Abort if the kernel reports weaker controls.
PREFLIGHT = """
import os
from pathlib import Path
import sys

group = Path("/proc/self/cgroup").read_text().strip()
if not group.startswith("0::/"):
    raise SystemExit(124)
root = Path("/sys/fs/cgroup") / group[4:]
quota, period = (root / "cpu.max").read_text().split()
if (
    int((root / "memory.max").read_text()) > int(sys.argv[1])
    or int((root / "memory.swap.max").read_text()) != 0
    or int((root / "pids.max").read_text()) > int(sys.argv[2])
    or int(quota) > 4 * int(period)
    or not 1 <= len(os.sched_getaffinity(0)) <= 4
):
    raise SystemExit(124)
if not Path(sys.argv[3]).is_file():
    raise SystemExit(125)
os.execv(sys.argv[4], sys.argv[4:])
"""


class Receipt(TypedDict):
    passed: bool
    exit_status: int
    result: str
    peak_bytes: int | None
    cpu_ns: int | None


def manager_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key in {"XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"}
    }


def manager(*args: str) -> str:
    try:
        result = subprocess.run(
            args, env=manager_env(), capture_output=True, text=True, timeout=12, check=True
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise Denied("user systemd sandbox manager unavailable or refused the operation") from error
    return result.stdout


def unit_name(token: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise Denied("invalid validation identifier")
    return "agent-harness-validation.service"


def settings(unit: str) -> dict[str, str]:
    fields = (
        "LoadState,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MemoryPeak,"
        "CPUUsageNSec,MemoryMax,MemorySwapMax,TasksMax,CPUQuotaPerSecUSec,ControlGroup,Description"
    )
    output = manager("/usr/bin/systemctl", "--user", "show", "--property", fields, unit)
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def stop(token: str) -> None:
    unit = unit_name(token)
    if settings(unit).get("Description") == token:
        manager("/usr/bin/systemctl", "--user", "stop", unit)
        state = settings(unit)
        if state.get("Description") != token:
            return
        if state.get("ActiveState") == "failed":
            manager("/usr/bin/systemctl", "--user", "reset-failed", unit)
        elif state.get("ActiveState") != "inactive":
            raise Denied("could not confirm sandbox termination")


def start(token: str, snapshot: Path, permit: Path, *, dependency: bool = False) -> None:
    from .dependency import ENTRY

    # systemd installs cgroup controls before exec. The program sees no D-Bus
    # socket, host home, Git metadata, inherited environment or network.
    cpus = " ".join(map(str, sorted(os.sched_getaffinity(0))[:4]))
    manager(
        "/usr/bin/systemd-run",
        "--user",
        "--quiet",
        "--no-block",
        "--expand-environment=no",
        "--unit",
        unit_name(token),
        "--description",
        token,
        "-p",
        "Type=exec",
        "-p",
        "RemainAfterExit=yes",
        "-p",
        "KillMode=control-group",
        "-p",
        "TimeoutStopSec=2s",
        "-p",
        f"RuntimeMaxSec={RUNTIME}s",
        "-p",
        f"MemoryMax={MEMORY}",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"TasksMax={TASKS}",
        "-p",
        f"CPUQuota={CPU}%",
        "-p",
        f"CPUAffinity={cpus}",
        "-p",
        "SystemCallFilter=~sched_setaffinity",
        "-p",
        "SystemCallErrorNumber=EPERM",
        "-p",
        "MemoryAccounting=yes",
        "-p",
        "StandardInput=null",
        "-p",
        "StandardOutput=null",
        "-p",
        "StandardError=null",
        "-p",
        "NoNewPrivileges=yes",
        "/usr/bin/python3",
        "-I",
        "-c",
        PREFLIGHT,
        str(MEMORY),
        str(TASKS),
        str(permit),
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr/bin",
        "/usr/bin",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--ro-bind-try",
        "/usr/lib64",
        "/usr/lib64",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(TEMP),
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(snapshot),
        "/workspace",
        "--chdir",
        "/workspace",
        "--",
        "/usr/bin/env",
        "-i",
        "HOME=/tmp",
        "/usr/bin/python3",
        "-I",
        "-B",
        f"/workspace/{ENTRY if dependency else 'validate.py'}",
    )


def integer(value: str | None) -> int | None:
    return int(value) if value and value.isdecimal() and int(value) < 2**64 - 1 else None


async def wait(token: str) -> Receipt:
    unit = unit_name(token)
    async with asyncio.timeout(RUNTIME + 15):
        while True:
            state = settings(unit)
            if state.get("LoadState") == "not-found" or state.get("Description") != token:
                raise Denied("sandbox service disappeared before reporting a result")
            if state.get("ActiveState") == "failed" or state.get("SubState") == "exited":
                limits = {
                    "MemoryMax": str(MEMORY),
                    "MemorySwapMax": "0",
                    "TasksMax": str(TASKS),
                    "CPUQuotaPerSecUSec": "4s",
                }
                if any(state.get(key) != value for key, value in limits.items()):
                    raise Denied("sandbox limit verification failed")
                status = integer(state.get("ExecMainStatus"))
                result = state.get("Result", "unknown")
                return {
                    "passed": state.get("ExecMainCode") == "1"
                    and status == 0
                    and result == "success",
                    "exit_status": status if status is not None else -1,
                    "result": result,
                    "peak_bytes": integer(state.get("MemoryPeak")),
                    "cpu_ns": integer(state.get("CPUUsageNSec")),
                }
            await asyncio.sleep(0.1)
    raise Denied("sandbox service exceeded its deadline")
