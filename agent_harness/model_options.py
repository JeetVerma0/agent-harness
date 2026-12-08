"""Validated, approval-bound model choices for the verified Codex adapter."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, replace

from .codex_provider import MODEL
from .workspace import Denied


@dataclass(frozen=True)
class Generation:
    model: str = MODEL
    effort: str = ""
    context_bytes: int = 2048
    output_bytes: int = 16_384
    timeout: int = 90
    attempts: int = 2


def validate(options: Generation) -> Generation:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", options.model):
        raise Denied("Model identifier must come from the Codex model catalog")
    if options.effort not in {"", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
        raise Denied("Unsupported reasoning effort; check the Codex model catalog")
    if (
        not 768 <= options.context_bytes <= 2048
        or not 512 <= options.output_bytes <= 16_384
        or not 10 <= options.timeout <= 90
        or not 1 <= options.attempts <= 2
    ):
        raise Denied("Invalid model context, output, timeout or retry limit")
    return options


def resolve(db: sqlite3.Connection, role: str, model: str = "", effort: str = "") -> Generation:
    options = Generation(
        model=os.environ.get("AGENT_HARNESS_CODEX_MODEL") or MODEL,
        effort=os.environ.get("AGENT_HARNESS_CODEX_EFFORT", ""),
    )
    for (profile,) in db.execute(
        "SELECT profile FROM model_profile WHERE role IN ('project', ?) ORDER BY role=?",
        (role, role),
    ):
        options = replace(options, **json.loads(profile))
    return validate(replace(options, model=model or options.model, effort=effort or options.effort))


def configure(
    db: sqlite3.Connection, role: str, settings: dict[str, str | int]
) -> dict[str, object]:
    if not settings.keys() <= asdict(Generation()).keys():
        raise Denied("Unknown model setting")
    validate(Generation(**settings))  # type: ignore[arg-type]
    with db:
        db.execute(
            "INSERT INTO model_profile VALUES (?,?) ON CONFLICT(role) DO UPDATE SET profile=excluded.profile",
            (role, json.dumps(settings)),
        )
    return {"role": role, **settings}
