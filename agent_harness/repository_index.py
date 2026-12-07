"""Incremental project-scoped lexical, symbol and dependency retrieval."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from .git_change import git, source_head
from .sensitive import SECRET, private_path
from .workspace import Denied, read_file

MAX_FILE = 16_384
MAX_INDEX = 24 * 1024**2
MAX_PATHS = 2500
CHUNK_BYTES = 4096
INDEX_SCHEMA = """
CREATE TABLE repo_index_state (
    id INTEGER PRIMARY KEY CHECK(id = 1), revision TEXT NOT NULL, overlay TEXT NOT NULL
);
CREATE TABLE repo_source (
    path TEXT PRIMARY KEY, digest TEXT NOT NULL, module TEXT NOT NULL
);
CREATE TABLE repo_chunk (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL REFERENCES repo_source(path) ON DELETE CASCADE,
    start INTEGER NOT NULL, end INTEGER NOT NULL, symbol TEXT NOT NULL, text TEXT NOT NULL,
    digest TEXT NOT NULL
);
CREATE INDEX repo_chunk_path ON repo_chunk(path);
CREATE INDEX repo_chunk_symbol ON repo_chunk(symbol);
CREATE VIRTUAL TABLE repo_lex USING fts5(symbol, path, text);
CREATE TABLE repo_import (
    path TEXT NOT NULL REFERENCES repo_source(path) ON DELETE CASCADE, module TEXT NOT NULL,
    PRIMARY KEY(path, module)
);
CREATE TABLE repo_vector (
    digest TEXT NOT NULL, model TEXT NOT NULL, vector TEXT NOT NULL, PRIMARY KEY(digest, model)
);
"""

Mode = Literal["baseline", "lexical", "graph", "hybrid"]


@dataclass(frozen=True)
class Chunk:
    path: str
    start: int
    end: int
    symbol: str
    text: str
    digest: str


class ContextPacket(TypedDict):
    revision: str
    overlay: str
    chunks: list[dict[str, str | int]]
    context: str
    bytes: int


class IndexReport(TypedDict):
    revision: str
    overlay: str
    files: int
    added_or_updated: int
    removed: int
    indexed_bytes: int
    chunks: int


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def module_name(path: str) -> str:
    module = path.removesuffix(".py").replace("/", ".")
    return module.removesuffix(".__init__")


def imports(path: str, syntax: ast.Module) -> set[str]:
    modules: set[str] = set()
    package = module_name(path).split(".")
    if not path.endswith("/__init__.py"):
        package = package[:-1]
    for node in ast.walk(syntax):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            prefix = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*prefix, *([node.module] if node.module else [])])
            if module:
                modules.add(module)
                modules.update(f"{module}.{alias.name}" for alias in node.names)
    return modules


def parse(path: str, text: str) -> tuple[list[Chunk], set[str]]:
    lines = text.splitlines(keepends=True)
    sections: list[tuple[int, int, str]] = []
    modules: set[str] = set()
    if path.endswith(".py"):
        try:
            syntax = ast.parse(text)
        except (SyntaxError, RecursionError):
            syntax = None
        if syntax:
            modules = imports(path, syntax)
            cursor = 1
            for node in syntax.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    first = min([node.lineno, *(x.lineno for x in node.decorator_list)])
                    last = node.end_lineno or first
                    if first > cursor:
                        sections.append((cursor, first - 1, ""))
                    sections.append((first, last, node.name))
                    cursor = last + 1
            if cursor <= len(lines):
                sections.append((cursor, len(lines), ""))
    if not sections:
        sections = [(1, len(lines), "")]
    chunks = []
    for start, end, name in sections:
        current: list[str] = []
        length = 0
        first = start
        for index in range(start, end + 1):
            line = lines[index - 1]
            size = len(line.encode())
            if current and length + size > CHUNK_BYTES:
                content = "".join(current)
                chunks.append(Chunk(path, first, index - 1, name, content, digest(content)))
                current, length, first = [], 0, index
            if size <= CHUNK_BYTES:
                current.append(line)
                length += size
            elif not current:
                first = index + 1
        if current:
            content = "".join(current)
            chunks.append(Chunk(path, first, end, name, content, digest(content)))
    return chunks, modules


EXCLUDED_COMPONENTS = frozenset({"node_modules", "build", "dist", "vendor", "__pycache__"})


def generated_path(path: str) -> bool:
    return any(part.startswith(".") or part in EXCLUDED_COMPONENTS for part in Path(path).parts)


def source_snapshot(root_fd: int, branch: str) -> tuple[str, list[tuple[str, str]]]:
    root = Path(f"/proc/{os.getpid()}/fd/{root_fd}")
    revision = source_head(root, branch)
    if git("-C", str(root), "rev-parse", "--verify", "HEAD").decode().strip() != revision:
        raise Denied("index branch must match the current checkout")
    raw = git("-C", str(root), "ls-files", "-z", "--cached").split(b"\0")
    if len(raw) > MAX_PATHS + 1:
        raise Denied("repository index path limit exceeded")
    files = []
    size = 0
    for encoded in sorted(set(raw[:-1])):
        if private_path(encoded) or not encoded.endswith(
            (b".py", b".md", b".txt", b".js", b".jsx", b".ts", b".tsx", b".css", b".html")
        ):
            continue
        try:
            path = encoded.decode("utf-8")
            if generated_path(path):
                continue
            data = read_file(root_fd, path, MAX_FILE)
            if SECRET.search(data) or b"\0" in data:
                continue
            text = data.decode("utf-8")
        except (Denied, OSError, UnicodeError):
            continue
        size += len(data)
        if size > MAX_INDEX:
            raise Denied("repository index byte limit exceeded")
        files.append((path, text))
    if source_head(root, branch) != revision:
        raise Denied("repository revision changed during indexing")
    return revision, files


class RepositoryIndex:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def rebuild(self, revision: str, files: list[tuple[str, str]]) -> IndexReport:
        old = dict(self.db.execute("SELECT path, digest FROM repo_source"))
        incoming = {path: digest(text) for path, text in files}
        removed = old.keys() - incoming.keys()
        updates = [(path, text) for path, text in files if old.get(path) != incoming[path]]
        overlay = digest(json.dumps(sorted(incoming.items())))
        with self.db:
            for path in sorted(removed | {path for path, _ in updates}):
                self.db.execute(
                    "DELETE FROM repo_lex WHERE rowid IN (SELECT id FROM repo_chunk WHERE path = ?)",
                    (path,),
                )
                self.db.execute("DELETE FROM repo_source WHERE path = ?", (path,))
            for path, text in updates:
                chunks, modules = parse(path, text)
                self.db.execute(
                    "INSERT INTO repo_source VALUES (?, ?, ?)",
                    (path, incoming[path], module_name(path)),
                )
                for chunk in chunks:
                    row = self.db.execute(
                        "INSERT INTO repo_chunk(path,start,end,symbol,text,digest) VALUES (?,?,?,?,?,?)",
                        (path, chunk.start, chunk.end, chunk.symbol, chunk.text, chunk.digest),
                    )
                    self.db.execute(
                        "INSERT INTO repo_lex(rowid,symbol,path,text) VALUES (?,?,?,?)",
                        (row.lastrowid, chunk.symbol, path, chunk.text),
                    )
                self.db.executemany(
                    "INSERT INTO repo_import VALUES (?, ?)",
                    [(path, name) for name in sorted(modules)],
                )
            self.db.execute(
                "DELETE FROM repo_vector WHERE NOT EXISTS "
                "(SELECT 1 FROM repo_chunk WHERE repo_chunk.digest = repo_vector.digest)"
            )
            self.db.execute(
                "INSERT INTO repo_index_state VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, overlay=excluded.overlay",
                (revision, overlay),
            )
        return {
            "revision": revision,
            "overlay": overlay,
            "files": len(files),
            "added_or_updated": len(updates),
            "removed": len(removed),
            "indexed_bytes": sum(len(text.encode()) for _, text in updates),
            "chunks": int(self.db.execute("SELECT COUNT(*) FROM repo_chunk").fetchone()[0]),
        }

    def linked(self, paths: list[str]) -> list[str]:
        if not paths:
            return []
        markers = ",".join("?" for _ in paths)
        query = (
            "SELECT DISTINCT i.path, s.path FROM repo_import i JOIN repo_source s ON i.module=s.module "
            f"WHERE i.path IN ({markers}) OR s.path IN ({markers}) ORDER BY i.path,s.path LIMIT 128"
        )
        return sorted(
            {path for row in self.db.execute(query, (*paths, *paths)) for path in row} - set(paths)
        )

    def missing_vectors(self, model: str, limit: int = 32) -> list[tuple[str, str]]:
        rows = self.db.execute(
            "SELECT digest, MIN(text) FROM repo_chunk WHERE digest NOT IN "
            "(SELECT digest FROM repo_vector WHERE model=?) GROUP BY digest ORDER BY digest LIMIT ?",
            (model, limit),
        )
        return [(row[0], row[1]) for row in rows]

    def save_vectors(self, model: str, vectors: list[tuple[str, list[float]]]) -> None:
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO repo_vector VALUES(?, ?, ?)",
                [(key, model, json.dumps(vector)) for key, vector in vectors],
            )

    def semantic_ids(self, model: str, query: list[float], candidates: list[int]) -> list[int]:
        if not candidates:
            return []
        markers = ",".join("?" for _ in candidates)
        rows = self.db.execute(
            "SELECT c.id, v.vector FROM repo_vector v JOIN repo_chunk c ON c.digest=v.digest "
            f"WHERE v.model=? AND c.id IN ({markers})",
            (model, *candidates),
        )
        scored = []
        for row in rows:
            vector = json.loads(row[1])
            if len(vector) == len(query):
                scored.append((-math.fsum(x * y for x, y in zip(vector, query)), row[0]))
        return [identifier for _, identifier in sorted(scored)]

    def candidates(self, query: str) -> list[int]:
        terms = list(dict.fromkeys(re.findall(r"[A-Za-z0-9_]+", query)))[:16]
        if not terms:
            raise Denied("query has no searchable terms")
        expression = " OR ".join(f'"{term}"' for term in terms)
        rows = self.db.execute(
            "SELECT rowid FROM repo_lex WHERE repo_lex MATCH ? "
            "ORDER BY bm25(repo_lex, 10.0, 3.0, 1.0), rowid LIMIT 128",
            (expression,),
        )
        return [row[0] for row in rows]

    def packet(
        self,
        query: str,
        mode: Mode,
        budget: int,
        semantic: tuple[str, list[float]] | None = None,
        *,
        paths: set[str] | None = None,
    ) -> ContextPacket:
        if not 128 <= budget <= 12_288:
            raise Denied("invalid retrieval byte budget")
        state = self.db.execute("SELECT revision, overlay FROM repo_index_state").fetchone()
        if state is None:
            raise Denied("project index is empty")
        if mode == "baseline":
            ids = [
                row[0] for row in self.db.execute("SELECT id FROM repo_chunk ORDER BY path,start")
            ]
        else:
            ids = self.candidates(query)
            if mode in {"graph", "hybrid"} and ids:
                seeds = [
                    self.db.execute("SELECT path FROM repo_chunk WHERE id=?", (key,)).fetchone()[0]
                    for key in ids[:8]
                ]
                neighbors = list(dict.fromkeys([*seeds, *self.linked(seeds)]))
                for path in neighbors:
                    ids.extend(
                        row[0]
                        for row in self.db.execute(
                            "SELECT id FROM repo_chunk WHERE path=? ORDER BY start LIMIT 3", (path,)
                        )
                    )
            if mode == "hybrid" and semantic:
                ranked = self.semantic_ids(*semantic, ids[:256])
                weights: dict[int, float] = {}
                for ordering in (ids, ranked):
                    for rank, key in enumerate(dict.fromkeys(ordering)):
                        weights[key] = weights.get(key, 0) + 1 / (rank + 60)
                ids = sorted(weights, key=lambda key: (-weights[key], key))
        chunks: list[dict[str, str | int]] = []
        seen: set[str] = set()
        contents: list[str] = []
        used = 0
        for key in dict.fromkeys(ids):
            row = self.db.execute("SELECT * FROM repo_chunk WHERE id=?", (key,)).fetchone()
            if paths is not None and row["path"] not in paths:
                continue
            if row["digest"] in seen:
                continue
            section = f"{row['path']}:{row['start']}-{row['end']}\n{row['text']}\n"
            size = len(section.encode())
            if used + size > budget:
                if mode == "baseline":
                    break
                continue
            if mode != "baseline" and len(chunks) >= 10:
                break
            seen.add(row["digest"])
            used += size
            contents.append(section)
            chunks.append({key: row[key] for key in ("path", "start", "end", "symbol")})
        return {
            "revision": state["revision"],
            "overlay": state["overlay"],
            "chunks": chunks,
            "context": "".join(contents),
            "bytes": used,
        }
