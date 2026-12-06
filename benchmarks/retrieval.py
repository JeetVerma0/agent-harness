"""Reproduce the paired Phase 4 repository-context benchmark on local Ollama."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import random
import re
import sqlite3
import statistics
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, TypeVar

from agent_harness.ollama_provider import EMBED, embed_texts, embedding_identity, request
from agent_harness.repository_index import INDEX_SCHEMA, Mode, RepositoryIndex
from agent_harness.workspace import exclusive, private_directory

MODES: tuple[Mode, ...] = ("baseline", "lexical", "graph", "hybrid")
REPEATS = 3
BUDGET = 9500
TASKS = (
    ("http_timeout", "seconds", 19),
    ("retry_window", "seconds", 24),
    ("batch_limit", "rows", 35),
    ("cache_lifetime", "minutes", 17),
    ("log_rotation", "files", 11),
    ("page_size", "rows", 38),
    ("warning_threshold", "percent", 63),
    ("report_window", "days", 21),
    ("idle_timeout", "seconds", 26),
    ("invoice_grace", "days", 14),
    ("signal_smoothing", "samples", 12),
    ("export_buffer", "items", 32),
    ("active_connections", "connections", 49),
    ("scan_interval", "seconds", 43),
    ("archive_retention", "days", 34),
    ("display_precision", "digits", 7),
    ("health_retries", "attempts", 5),
    ("cache_tiles", "tiles", 15),
    ("queue_capacity", "jobs", 53),
    ("normalization_scale", "units", 29),
)


class Trial(TypedDict):
    task: str
    repeat: int
    mode: Mode
    correct: bool
    gold_retrieved: bool
    input_tokens: int
    retrieval_tokens: int
    output_tokens: int
    latency_ms: int
    bytes: int
    packet_digest: str


T = TypeVar("T")


def batches(items: list[T], amount: int) -> list[list[T]]:
    return [items[start : start + amount] for start in range(0, len(items), amount)]


def corpus() -> list[tuple[str, str]]:
    files = [
        (
            "README.md",
            "# Service settings\nEach module owns one default. Public entrypoints delegate through services.py.\n",
        ),
    ]
    imports = []
    for position, (name, unit, value) in enumerate(TASKS):
        imports.append(f"from settings.{name} import {name}")
        class_name = "".join(part.title() for part in name.split("_"))
        implementation = (
            f"class {class_name}:\n"
            f'    """Configured service setting in {unit}."""\n\n'
            f"    def default(self) -> int:\n        return {value}\n\n"
            f"def {name}() -> int:\n    return {class_name}().default()\n"
            if position % 4 == 0
            else f'def {name}() -> int:\n    """Default setting measured in {unit}."""\n'
            f"    return {value}\n"
        )
        files.extend(
            (
                (f"settings/{name}.py", implementation),
                (
                    f"tests/test_{name}.py",
                    f"from settings.{name} import {name}\n\n"
                    f"def test_valid_{name}() -> None:\n    actual = {name}()\n    assert actual > 0\n",
                ),
            )
        )
    files.append(("services.py", "\n".join(imports) + "\n"))
    return sorted(files)


def implementation(context: str, name: str) -> int | None:
    sections = re.split(r"(?m)^([A-Za-z0-9_./-]+):[0-9]+-[0-9]+\n", context)
    target = f"settings/{name}.py"
    trees = []
    for path, text in zip(sections[1::2], sections[2::2], strict=True):
        if path == target:
            try:
                trees.extend(ast.parse(text).body)
            except SyntaxError:
                return None
    function = next(
        (tree for tree in trees if isinstance(tree, ast.FunctionDef) and tree.name == name), None
    )
    if function is None or not isinstance(function.body[-1], ast.Return):
        return None
    value = function.body[-1].value
    if isinstance(value, ast.Constant) and type(value.value) is int:
        return value.value
    if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
        return None
    initializer = value.func.value
    if not isinstance(initializer, ast.Call) or not isinstance(initializer.func, ast.Name):
        return None
    for tree in trees:
        if isinstance(tree, ast.ClassDef) and tree.name == initializer.func.id:
            for method in tree.body:
                if (
                    isinstance(method, ast.FunctionDef)
                    and method.name == value.func.attr
                    and isinstance(method.body[-1], ast.Return)
                ):
                    returned = method.body[-1].value
                    if isinstance(returned, ast.Constant) and type(returned.value) is int:
                        return returned.value
    return None


def prepare(index: RepositoryIndex, model: str) -> tuple[dict[str, tuple[list[float], int]], int]:
    tokens = 0
    while pending := index.missing_vectors(model, 8):
        vectors, count = embed_texts([text for _, text in pending], keep_alive=120)
        if count is None:
            raise RuntimeError("embedding token count missing")
        tokens += count
        index.save_vectors(model, list(zip([key for key, _ in pending], vectors, strict=True)))
    queries = {}
    for name, _, _ in TASKS:
        vectors, count = embed_texts([name], keep_alive=120)
        if count is None:
            raise RuntimeError("query token count missing")
        queries[name] = (vectors[0], count)
    return queries, tokens


def run_trial(
    index: RepositoryIndex,
    model: str,
    name: str,
    expected: int,
    repeat: int,
    mode: Mode,
    query: tuple[list[float], int],
    amortized: int,
    counts: dict[str, int],
) -> Trial:
    start = time.monotonic_ns()
    packet = index.packet(name, mode, BUDGET, (model, query[0]) if mode == "hybrid" else None)
    value = implementation(packet["context"], name)
    elapsed = (time.monotonic_ns() - start) // 1_000_000
    rendered = packet["context"]
    packet_digest = hashlib.sha256(rendered.encode()).hexdigest()
    tokens = counts.get(packet_digest)
    if tokens is None:
        _, observed = embed_texts([rendered], keep_alive=120)
        if observed is None:
            raise RuntimeError("embedding tokenizer omitted its observed input count")
        counts[packet_digest] = tokens = observed
    return {
        "task": name,
        "repeat": repeat,
        "mode": mode,
        "correct": value == expected,
        "gold_retrieved": any(chunk["path"] == f"settings/{name}.py" for chunk in packet["chunks"]),
        "input_tokens": tokens,
        "retrieval_tokens": query[1] + amortized if mode == "hybrid" else 0,
        "output_tokens": 0,
        "latency_ms": elapsed,
        "bytes": packet["bytes"],
        "packet_digest": packet_digest,
    }


def evaluate(trials: list[Trial]) -> dict[str, object]:
    baseline = {
        (item["task"], item["repeat"]): item for item in trials if item["mode"] == "baseline"
    }
    if len(baseline) != len(TASKS) * REPEATS:
        raise RuntimeError("incomplete baseline")
    baseline_correct = sum(item["correct"] for item in baseline.values())
    result: dict[str, object] = {}
    for mode in MODES:
        selected = [item for item in trials if item["mode"] == mode]
        if len(selected) != len(baseline):
            raise RuntimeError("incomplete paired trial set")
        gains = []
        for item in selected:
            control = baseline[item["task"], item["repeat"]]["input_tokens"]
            gains.append((control - item["input_tokens"] - item["retrieval_tokens"]) / control)
        grouped = list(batches(gains, REPEATS))
        rng = random.Random(38)
        samples = sorted(
            statistics.median(v for group in rng.choices(grouped, k=len(grouped)) for v in group)
            for _ in range(1000)
        )
        result[mode] = {
            "correct": sum(item["correct"] for item in selected),
            "gold_retrieval": sum(item["gold_retrieved"] for item in selected),
            "median_input_savings": round(statistics.median(gains), 4),
            "bootstrap_95": [round(samples[25], 4), round(samples[974], 4)],
            "input_tokens": sum(
                item["input_tokens"] + item["retrieval_tokens"] for item in selected
            ),
            "output_tokens": sum(item["output_tokens"] for item in selected),
            "passes_quality_and_savings": sum(item["correct"] for item in selected)
            >= baseline_correct
            and statistics.median(gains) >= 0.20,
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    fixtures = corpus()
    revision = hashlib.sha256(json.dumps(fixtures).encode()).hexdigest()
    lock = Path(f"/run/user/{os.getuid()}")
    private_directory(lock)
    with exclusive(lock / "agent-harness-ollama.lock"), TemporaryDirectory() as directory:
        db = sqlite3.connect(Path(directory) / "index.sqlite")
        db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = sqlite3.Row
        db.executescript(INDEX_SCHEMA)
        index = RepositoryIndex(db)
        index.rebuild(revision, fixtures)
        model = embedding_identity()
        queries, indexing_tokens = prepare(index, model)
        trials: list[Trial] = []
        amortized = (indexing_tokens + len(TASKS) * REPEATS - 1) // (len(TASKS) * REPEATS)
        header = {
            "corpus": revision,
            "embedding": model,
            "method": "ollama-context-tokenizer-unique-packets-and-ast-evidence-v2",
            "indexing_tokens": indexing_tokens,
            "amortized_index_tokens_per_hybrid_trial": amortized,
        }
        previous: list[Trial] = []
        if args.report.exists():
            recorded = json.loads(args.report.read_text())
            if any(recorded.get(key) != value for key, value in header.items()):
                raise RuntimeError("benchmark checkpoint does not match its frozen inputs")
            previous = recorded["trials"]
        counts = {trial["packet_digest"]: trial["input_tokens"] for trial in previous}
        try:
            for number, (name, _, expected) in enumerate(TASKS):
                for repeat in range(REPEATS):
                    shift = (number + repeat) % len(MODES)
                    for mode in MODES[shift:] + MODES[:shift]:
                        offset = len(trials)
                        if offset < len(previous):
                            old = previous[offset]
                            if (old["task"], old["repeat"], old["mode"]) != (name, repeat, mode):
                                raise RuntimeError("benchmark checkpoint order changed")
                            trials.append(old)
                            continue
                        trial = run_trial(
                            index,
                            model,
                            name,
                            expected,
                            repeat,
                            mode,
                            queries[name],
                            amortized,
                            counts,
                        )
                        trials.append(trial)
                        stage = args.report.with_suffix(".tmp")
                        stage.write_text(json.dumps(header | {"trials": trials}, indent=2) + "\n")
                        stage.replace(args.report)
                    print(f"{name} repeat {repeat + 1}: {len(trials)} trials", flush=True)
        finally:
            request("embed", {"model": EMBED, "keep_alive": 0})
            db.close()
    summary = evaluate(trials)
    args.report.write_text(
        json.dumps(
            header
            | {"summary": summary, "distinct_measured_packets": len(counts), "trials": trials},
            indent=2,
        )
        + "\n"
    )
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
