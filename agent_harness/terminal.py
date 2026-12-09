"""Interactive, reviewed CLI workflow and stable JSON escape hatch."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import cast

Call = Callable[[dict[str, str | int]], Awaitable[object]]


def printable(text: object) -> str:
    return "".join(char if char.isprintable() or char in "\n\t" else "?" for char in str(text))


def show_diagnostics(report: dict[str, object], *, machine: bool) -> None:
    if machine:
        print(json.dumps(report))
        return
    print(f"Python {report['python']} · SQLite {report['sqlite']} · private Unix sockets available")
    print(printable(f"Local state: {report['state']}"))
    for name in ("codex", "ollama"):
        provider = cast(dict[str, object], report[name])
        print(printable(f"{name.title()}: {provider['status']}"))
        if provider.get("error"):
            print(printable(provider["error"]))
        if name == "codex" and provider.get("models"):
            for model, efforts in cast(dict[str, list[str]], provider["models"]).items():
                print(printable(f"  {model} · {', '.join(efforts)}"))


async def guided_work(
    call: Call, initial: dict[str, str | int], project: str, *, interactive: bool
) -> None:
    result = await call(initial)
    if not interactive:
        print(json.dumps(result))
        return
    actions = {
        "packet": ("work-send", "model", "digest", "Send this exact packet to Codex?"),
        "model-paused": (
            "work-send",
            "model",
            "digest",
            "Authorize another budgeted model attempt?",
        ),
        "replan": ("work-replan", "", "", "Prepare a separate architecture packet?"),
        "repair": ("work-repair", "workflow", "digest", "Authorize one final scoped correction?"),
        "plan": (
            "work-build",
            "model",
            "result_digest",
            "Approve these edits and run the scoped workflow?",
        ),
        "resume-build": ("work-build", "workflow", "digest", "Resume this reviewed workflow?"),
        "integrate": (
            "work-integrate",
            "integration",
            "digest",
            "Commit this validated diff to the shown branch?",
        ),
    }
    displayed_progress = None
    while True:
        view = cast(dict[str, object], result)
        phase = cast(str, view["phase"])
        if phase == "building":
            workflow = cast(dict[str, object], view["workflow"])
            nodes = cast(list[dict[str, str]], workflow["nodes"])
            completed = sum(node["status"] == "completed" for node in nodes)
            if completed != displayed_progress:
                print(
                    f"Running approved workflow · {completed}/{len(nodes)} steps complete",
                    flush=True,
                )
                displayed_progress = completed
            await asyncio.sleep(2)
            result = await call({"op": "work-show", "id": cast(str, view["id"])})
            continue
        print(
            printable(
                f"{project} · {view['description']}\nStage: {phase} · Destination: {view['destination']}"
            )
        )
        usage = cast(dict[str, int], view["usage"])
        print(
            f"Reported {usage['input']} input / {usage['output']} output · budget remaining {usage['remaining']} · unknown attempts {usage['unknown']}"
        )
        model = cast(dict[str, object], view["model"])
        integration = cast(dict[str, object] | None, view["integration"])
        if phase in {"packet", "model-paused"}:
            print(printable(model["packet"]))
        if phase == "plan":
            print(
                printable(
                    json.dumps(
                        view.get("envelope") or model["result"], indent=2, ensure_ascii=False
                    )
                )
            )
        if phase == "integrate":
            print(printable(view["diff"]))
        error = (integration or {}).get("error") or view.get("envelope_error") or model.get("error")
        if error:
            print(printable(error))
        if phase == "validate":
            print("Validating the exact combined candidate…", flush=True)
            result = await call({"op": "work-validate", "id": cast(str, view["id"])})
            continue
        if phase == "done":
            print(
                printable(
                    f"Committed {(integration or {}).get('commit_oid')} to {view['destination']}"
                )
            )
            return
        if phase not in actions:
            print(f"Resume with work --resume {view['id']}")
            return
        operation, section, digest_key, question = actions[phase]
        try:
            approved = input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}
        except (EOFError, KeyboardInterrupt):
            approved = False
        if not approved:
            print(f"Saved. Resume with work --resume {view['id']}")
            return
        payload: dict[str, str | int] = {"op": operation, "id": cast(str, view["id"])}
        if section:
            revision = cast(dict[str, str | int], view[section])
            payload.update(
                version=revision["version"],
                digest=cast(str, view.get("approval")) or revision[digest_key],
            )
        result = await call(payload)
