"""Independent release evidence for the supported offline Python profile."""

from __future__ import annotations

import ast
import base64
import builtins
import hashlib
import json
import re
import sqlite3
import stat
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, cast

from . import crypto_policy
from .git_change import source_head
from .integration import Integration
from .publication import check_history
from .workspace import Denied

POLICY = 2
LOCK = re.compile(
    r"([A-Za-z0-9][-A-Za-z0-9_.]*)==([0-9][A-Za-z0-9.!+_-]*) --hash=sha256:([a-f0-9]{64})"
)
ADVISORY = re.compile(r"[A-Z0-9][-A-Z0-9_.]{2,79}", re.IGNORECASE)
PACKAGE_FILES = {
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "Pipfile",
    "Pipfile.lock",
    "poetry.lock",
    "uv.lock",
    "requirements.txt",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Gemfile",
    "Dockerfile",
}
SAFE_IMPORTS = {
    "abc",
    "collections",
    "dataclasses",
    "decimal",
    "enum",
    "fractions",
    "functools",
    "hashlib",
    "itertools",
    "json",
    "math",
    "operator",
    "re",
    "statistics",
    "string",
    "typing",
    "unittest",
    "uuid",
}
PROFILE_IMPORTS = {
    "socket": "hybrid-tls",
    "ssl": "hybrid-tls",
    "http": "hybrid-tls",
    "urllib": "hybrid-tls",
    "argon2": "argon2id",
    "bcrypt": "argon2id",
    "cryptography": "approved-crypto",
    "sqlite3": "authenticated-storage",
    "secrets": "credential-boundary",
    "getpass": "argon2id",
    "os": "host-environment-boundary",
    "subprocess": "execution-boundary",
}
DYNAMIC = {
    "compile",
    "eval",
    "exec",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "open",
    "input",
    "classmethod",
    "staticmethod",
}
SAFE_VALIDATION_IMPORTS = SAFE_IMPORTS | {"pathlib", "runpy"}


# The automatically signed profile covers pure, offline Python modules.
# The separately sandboxed, base-owned validator may use I/O.
PURE_NODES = (
    ast.Module,
    ast.Expr,
    ast.Constant,
    ast.Assign,
    ast.AnnAssign,
    ast.Name,
    ast.Store,
    ast.Load,
    ast.FunctionDef,
    ast.arguments,
    ast.arg,
    ast.Return,
    ast.If,
    ast.IfExp,
    ast.Compare,
    ast.cmpop,
    ast.BoolOp,
    ast.boolop,
    ast.BinOp,
    ast.operator,
    ast.UnaryOp,
    ast.unaryop,
    ast.Call,
    ast.keyword,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Set,
    ast.Subscript,
    ast.Slice,
    ast.Pass,
)
PURE_CALLS = {
    "abs",
    "all",
    "any",
    "bool",
    "dict",
    "float",
    "int",
    "len",
    "list",
    "max",
    "min",
    "round",
    "set",
    "sorted",
    "str",
    "sum",
    "tuple",
}
UNSAFE_BUILTINS = frozenset(vars(builtins)) - PURE_CALLS


class Dependency(TypedDict):
    name: str
    version: str
    sha256: str


class Finding(TypedDict):
    rule: str
    path: str
    line: int
    severity: str
    detail: str


def finding(rule: str, path: str, detail: str, line: int = 0) -> Finding:
    return {"rule": rule, "path": path, "line": line, "severity": "blocking", "detail": detail}


def scan_python(path: str, data: bytes, modules: set[str]) -> list[Finding]:
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError):
        return [finding("python-syntax", path, "Python syntax could not be analyzed")]
    results = []
    pure = path != "validate.py"
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    for node in ast.walk(tree):
        if pure and not isinstance(node, PURE_NODES):
            results.append(
                finding(
                    "unsupported-source-operation",
                    path,
                    "Operation falls outside the signed offline profile",
                    getattr(node, "lineno", 0),
                )
            )
        if (
            pure
            and isinstance(node, ast.Call)
            and (not isinstance(node.func, ast.Name) or node.func.id not in PURE_CALLS | functions)
        ):
            results.append(
                finding(
                    "unverified-call",
                    path,
                    "Call target is outside the offline profile",
                    node.lineno,
                )
            )
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imported = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                results.append(
                    finding(
                        "unresolved-import",
                        path,
                        "Wildcard import prevents static scope verification",
                        node.lineno,
                    )
                )
            for module in imported:
                root = module.split(".")[0]
                allowed = SAFE_VALIDATION_IMPORTS if path == "validate.py" else SAFE_IMPORTS
                if root not in allowed and root not in modules:
                    rule = PROFILE_IMPORTS.get(root, "unverified-capability")
                    results.append(
                        finding(
                            rule,
                            path,
                            f"Import {root[:80]!r} requires a supported evidence profile",
                            node.lineno,
                        )
                    )
        if isinstance(node, ast.Name) and node.id in DYNAMIC:
            results.append(
                finding(
                    "dynamic-or-file-access",
                    path,
                    "Dynamic execution or direct access requires review",
                    node.lineno,
                )
            )
        if (
            isinstance(node, ast.Name)
            and pure
            and (node.id in UNSAFE_BUILTINS or node.id.startswith("__"))
        ):
            results.append(
                finding(
                    "unverified-builtin-reference",
                    path,
                    "Builtin and runtime namespace references must use the offline allowlist",
                    node.lineno,
                )
            )
        if (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("__")
            and node.attr.endswith("__")
        ):
            results.append(
                finding(
                    "runtime-introspection",
                    path,
                    "Runtime introspection requires review",
                    node.lineno,
                )
            )
    return results


def inventory(entries: list[tuple[str, str, bytes]]) -> tuple[list[Dependency], list[Finding]]:
    dependencies: dict[str, Dependency] = {}
    issues: list[Finding] = []
    for name, _, data in entries:
        filename = Path(name).name
        if filename in PACKAGE_FILES or (
            filename.startswith("requirements") and filename.endswith(".txt")
        ):
            issues.append(
                finding(
                    "unsupported-dependency-manifest",
                    name,
                    "Manifest needs a supported locked build profile",
                )
            )
        if name != "requirements.lock":
            continue
        try:
            lines = data.decode("ascii").splitlines()
        except UnicodeError:
            issues.append(finding("unsupported-dependency-lock", name, "Lock must use ASCII"))
            continue
        for line_number, line in enumerate(lines, 1):
            if not line.strip() or line.startswith("#"):
                continue
            match = LOCK.fullmatch(line)
            if not match:
                issues.append(
                    finding(
                        "unlocked-dependency",
                        name,
                        "Exact version and SHA-256 are required",
                        line_number,
                    )
                )
                continue
            package, version, digest = match.groups()
            canonical = re.sub(r"[-_.]+", "-", package.lower())
            if canonical in dependencies:
                issues.append(
                    finding("ambiguous-dependency", name, "Duplicate lock entry", line_number)
                )
            dependencies[canonical] = {"name": canonical, "version": version, "sha256": digest}
    if len(dependencies) > 100:
        raise Denied("release dependency inventory exceeds its bound")
    return list(dependencies.values()), issues


def sbom(commit: str, dependencies: list[Dependency]) -> dict[str, object]:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "metadata": {"component": {"type": "application", "name": "candidate", "version": commit}},
        "components": [
            {
                "type": "library",
                "name": dep["name"],
                "version": dep["version"],
                "hashes": [{"alg": "SHA-256", "content": dep["sha256"]}],
                "purl": f"pkg:pypi/{dep['name']}@{dep['version'].replace('+', '%2B')}",
            }
            for dep in sorted(dependencies, key=lambda item: item["name"])
        ],
    }


def osv(dependency: Dependency) -> list[dict[str, object]]:
    payload = json.dumps(
        {
            "package": {"ecosystem": "PyPI", "name": dependency["name"]},
            "version": dependency["version"],
        }
    ).encode()
    try:
        result = subprocess.run(
            [
                "/usr/bin/curl",
                "--disable",
                "--silent",
                "--fail",
                "--max-time",
                "12",
                "--max-filesize",
                str(512 * 1024),
                "--tlsv1.3",
                "--tls-max",
                "1.3",
                "--curves",
                "X25519MLKEM768",
                "--proto",
                "=https",
                "--noproxy",
                "*",
                "--header",
                "Content-Type: application/json",
                "--data-binary",
                "@-",
                "https://api.osv.dev/v1/query",
            ],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=crypto_policy.ENV,
            timeout=15,
            check=True,
        )
        if len(result.stdout) > 512 * 1024:
            raise Denied("advisory response exceeded its bound")
        parsed = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Denied("advisory response unavailable under required hybrid TLS") from error
    if not isinstance(parsed, dict) or parsed.keys() - {"vulns"}:
        raise Denied("unrecognized advisory response")
    records = parsed.get("vulns", [])
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        raise Denied("unrecognized advisory records")
    return cast(list[dict[str, object]], records)


def fixes(record: dict[str, object], package: str) -> list[str]:
    matches = set()
    affected = record.get("affected")
    if not isinstance(affected, list):
        return []
    for section in affected:
        if not isinstance(section, dict):
            continue
        metadata = section.get("package")
        if (
            not isinstance(metadata, dict)
            or metadata.get("ecosystem") != "PyPI"
            or metadata.get("name") != package
        ):
            continue
        ranges = section.get("ranges")
        if not isinstance(ranges, list):
            continue
        for affected_range in ranges:
            events = affected_range.get("events") if isinstance(affected_range, dict) else None
            if isinstance(events, list):
                for event in events:
                    value = event.get("fixed") if isinstance(event, dict) else None
                    if isinstance(value, str) and re.fullmatch(
                        r"[0-9][A-Za-z0-9.!+_-]{0,39}", value
                    ):
                        matches.add(value)
    return sorted(matches)


def signer_fingerprint(public: bytes) -> str:
    description = crypto_policy.run("pkey", "-pubin", "-text_pub", "-noout", data=public)
    if not description.startswith(b"ML-DSA-65 "):
        raise Denied("release evidence requires an ML-DSA-65 signing key")
    return hashlib.sha256(
        crypto_policy.run("pkey", "-pubin", "-outform", "DER", data=public)
    ).hexdigest()


def revoke_signer(db: sqlite3.Connection, path: Path) -> str:
    with path.open("rb") as stream:
        public = stream.read(8193)
    if len(public) > 8192 or not public.startswith(b"-----BEGIN PUBLIC KEY-----"):
        raise Denied("a bounded ML-DSA public key is required")
    fingerprint = signer_fingerprint(public)
    now = time.time_ns()
    with db:
        db.execute("INSERT OR IGNORE INTO revoked_recipient VALUES (?,?)", (fingerprint, now))
        db.execute(
            "INSERT INTO crypto_event(operation,target,suite,reason,timestamp) VALUES (?,?,?,?,?)",
            ("signer-revoked", fingerprint, "ML-DSA-65", None, now),
        )
        db.execute(
            "DELETE FROM release_report WHERE json_extract(report,'$.signature.fingerprint')=?",
            (fingerprint,),
        )
    return fingerprint


def signature(payload: bytes, key: Path, directory: Path, db: sqlite3.Connection) -> dict[str, str]:
    info = key.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != directory.stat().st_uid
        or info.st_mode & 0o077
    ):
        raise Denied("release signing requires an owner-private key")
    public = crypto_policy.run("pkey", "-in", str(key.absolute()), "-pubout")
    fingerprint = signer_fingerprint(public)
    if db.execute("SELECT 1 FROM revoked_recipient WHERE fingerprint=?", (fingerprint,)).fetchone():
        raise Denied("release signing key has been revoked")
    with TemporaryDirectory(prefix="release-", dir=directory) as workspace:
        base = Path(workspace)
        content = base / "report"
        content.write_bytes(payload)
        verifier = base / "verify.pem"
        verifier.write_bytes(public)
        output = base / "report.sig"
        crypto_policy.run(
            "pkeyutl",
            "-sign",
            "-rawin",
            "-inkey",
            str(key.absolute()),
            "-in",
            str(content),
            "-out",
            str(output),
        )
        crypto_policy.run(
            "pkeyutl",
            "-verify",
            "-rawin",
            "-pubin",
            "-inkey",
            str(verifier),
            "-in",
            str(content),
            "-sigfile",
            str(output),
        )
        return {
            "algorithm": "ML-DSA-65",
            "fingerprint": fingerprint,
            "public_key": public.decode("ascii"),
            "signature": base64.b64encode(output.read_bytes()).decode("ascii"),
        }


def evaluate(
    integration: Integration, name: str, *, query_osv: bool, signing_key: Path | None
) -> dict[str, object]:
    row = integration.row(name)
    if (
        row["status"] != "integrated"
        or source_head(integration.changes.source, row["branch"]) != row["commit_oid"]
    ):
        raise Denied("release evidence requires the unchanged integrated commit")
    commit = cast(str, row["commit_oid"])
    tree = cast(str, row["tree"])
    broker = integration.broker(row)
    entries = broker.entries(tree, scan=True)
    dependencies, findings = inventory(entries)
    try:
        check_history([commit], broker.command, public=False)
    except ValueError:
        findings.append(
            finding("history-disclosure", ".", "Git history failed the secret and path scan")
        )
    modules = {
        path.split("/", 1)[0].removesuffix(".py") for path, _, _ in entries if path.endswith(".py")
    }
    if modules & (SAFE_IMPORTS | PROFILE_IMPORTS.keys() | SAFE_VALIDATION_IMPORTS):
        findings.append(
            finding(
                "shadowed-runtime-module", ".", "Project files shadow a reserved runtime module"
            )
        )
    if not modules - {"validate"}:
        findings.append(
            finding("missing-application", ".", "No supported Python application entry was found")
        )
    for path, _, source in entries:
        if path.endswith(".py"):
            findings.extend(scan_python(path, source, modules))
        elif not path.endswith((".md", ".txt", ".lock", ".json")) and Path(path).name not in {
            ".gitignore",
            "LICENSE",
        }:
            findings.append(
                finding(
                    "unsupported-executable-profile",
                    path,
                    "File needs a supported language or build profile",
                )
            )
    advisory_results = []
    if dependencies:
        # The current sandbox does not install dependencies into a hash-verified
        # release environment, so inventory is diagnostic rather than an exemption.
        findings.append(
            finding(
                "unverified-dependency-build",
                "requirements.lock",
                "Hash-verified installation and dynamic testing are unavailable",
            )
        )
        if query_osv:
            for dependency in dependencies:
                try:
                    records = osv(dependency)
                except Denied:
                    findings.append(
                        finding(
                            "advisory-unavailable",
                            "requirements.lock",
                            "OSV evidence is unavailable",
                        )
                    )
                    break
                for record in records:
                    advisory = record.get("id")
                    if isinstance(advisory, str) and ADVISORY.fullmatch(advisory):
                        advisory_results.append(
                            {
                                "package": dependency["name"],
                                "advisory": advisory,
                                "candidate_fixed_versions": fixes(record, dependency["name"]),
                            }
                        )
                        findings.append(
                            finding(
                                "known-dependency-advisory",
                                "requirements.lock",
                                f"{dependency['name']} matched {advisory}",
                            )
                        )
        else:
            findings.append(
                finding(
                    "advisory-egress-required",
                    "requirements.lock",
                    "Exact package advisory queries require owner authorization",
                )
            )
    receipt = json.loads(row["receipt"]) if row["receipt"] else None
    if (
        not isinstance(receipt, dict)
        or receipt.get("passed") is not True
        or receipt.get("exit_status") != 0
    ):
        findings.append(
            finding("missing-dynamic-validation", ".", "No passing combined-tree sandbox evidence")
        )
    if signing_key is None:
        findings.append(
            finding("missing-release-signature", ".", "An owner ML-DSA-65 signing key is required")
        )
    report: dict[str, object] = {
        "policy_version": POLICY,
        "profile": "offline-python-stdlib",
        "commit": commit,
        "tree": tree,
        "validation_sha256": hashlib.sha256(row["receipt"].encode()).hexdigest()
        if isinstance(receipt, dict)
        else None,
        "threat_model": {
            "assets": ["candidate source", "validation evidence", "release identity"],
            "boundaries": [
                "private Git broker",
                "sandboxed dynamic validation",
                "owner-held signing key",
            ],
            "checked": [
                "candidate history and files",
                "locked dependency inventory",
                "unsafe language capabilities",
            ],
            "unsupported": [
                "deployed authorization",
                "remote transport",
                "password storage",
                "hosted secret stores",
            ],
            "decision": "Unsupported capabilities block release instead of lowering the policy.",
            "observed_capability_requirements": sorted(
                {
                    item["rule"]
                    for item in findings
                    if item["rule"] in PROFILE_IMPORTS.values()
                    or item["rule"]
                    in {"unverified-dependency-build", "unsupported-executable-profile"}
                }
            ),
        },
        "findings": findings,
        "advisories": advisory_results,
        "sbom": sbom(commit, dependencies),
        "release_ready": not findings,
        "assessed_at": int(time.time()),
    }
    if signing_key is not None and not findings:
        canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
        report["signature"] = signature(
            canonical, signing_key, integration.changes.directory, integration.db
        )
    if source_head(integration.changes.source, row["branch"]) != commit:
        raise Denied("integrated commit changed during assessment")
    with integration.db:
        integration.db.execute(
            "INSERT OR REPLACE INTO release_report VALUES(?,?,?,?)",
            (name, commit, POLICY, json.dumps(report, sort_keys=True)),
        )
    return report
