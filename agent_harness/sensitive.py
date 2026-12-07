"""Shared checks for private paths and common credentials."""

import fnmatch
import os
import re

PRIVATE_DIRS = {".agent-harness", ".agents", ".aws", ".codex", ".ssh", ".gnupg", "__pycache__"}
PRIVATE_NAMES = (
    ".env",
    ".env.*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "auth.json",
    "credentials.json",
    "*.sqlite*",
    "*.db",
    "*.db-*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.cms",
    "id_rsa*",
    "id_ed25519*",
)
SECRET = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    rb"|(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|xox[baprs]-)[A-Za-z0-9_-]{20,}"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}"
    rb"|https?://[^/\s:@]+:[^/\s@]+@"
    rb"|(?i:\b(?:api[_-]?key|client[_-]?secret|access[_-]?token|password)"
    rb"\s*[:=]\s*['\"][A-Za-z0-9_./+=-]{16,}['\"])"
)


def private_path(path: bytes) -> bool:
    parts = os.fsdecode(path).lower().split("/")
    name = parts[-1]
    return bool(PRIVATE_DIRS.intersection(parts)) or (
        name != ".env.example" and any(fnmatch.fnmatchcase(name, p) for p in PRIVATE_NAMES)
    )
