"""A project-owned wheel intake and offline validation for locked dependency fixes."""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import sys
import zipfile
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from pathlib import Path

from .sensitive import SECRET
from .workspace import Denied, private_directory, read_file

LOCKFILE = "requirements.lock"
ENTRY = "dependency-validation.py"
DIRECTORY = "dependency-wheel"
WHEEL_LIMIT = 2 * 1024**2
EXPANDED_LIMIT = 8 * 1024**2
WHEEL = re.compile(r"([a-z][a-z0-9_]{0,62})-([0-9][a-zA-Z0-9_.+!]{0,39})-py3-none-any\.whl")
MEMBER = re.compile(
    r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,100}/){0,8}[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,100}"
)


@dataclass(frozen=True)
class Fix:
    wheel: str
    sha256: str
    previous: str
    name: str
    version: str


def inspect(directory: Path, filename: str, sha256: str) -> tuple[str, str, dict[str, bytes]]:
    name = WHEEL.fullmatch(filename)
    if name is None or not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise Denied("requires a named py3-none-any wheel and lowercase SHA-256")
    module, version = name.groups()
    if module in sys.stdlib_module_names:
        raise Denied("wheel cannot shadow a standard-library module")
    inbox = directory / "wheel-inbox"
    private_directory(inbox)

    fd = os.open(inbox, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        raw = read_file(fd, filename, WHEEL_LIMIT)
    finally:
        os.close(fd)
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise Denied("wheel hash differs from the independently supplied digest")
    prefix = f"{module}-{version}.dist-info/"
    package: dict[str, bytes] = {}
    metadata: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > 128 or sum(entry.file_size for entry in entries) > EXPANDED_LIMIT:
                raise Denied("wheel exceeds the extraction bounds")
            seen: set[str] = set()
            for entry in entries:
                path = entry.filename
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    not MEMBER.fullmatch(path)
                    or entry.orig_filename != path
                    or path in seen
                    or mode not in {0, stat.S_IFREG}
                    or entry.flag_bits & 1
                ):
                    raise Denied("wheel contains an unsafe or duplicate entry")
                seen.add(path)
                if path in {prefix + leaf for leaf in ("METADATA", "WHEEL", "RECORD")}:
                    metadata[path.removeprefix(prefix)] = archive.read(entry)
                elif (path == module + ".py" or path.startswith(module + "/")) and path.endswith(
                    ".py"
                ):
                    data = archive.read(entry)
                    if SECRET.search(data) or b"\0" in data:
                        raise Denied("wheel code contains a likely secret or binary data")
                    package[path] = data
                else:
                    raise Denied(
                        "wheel profile excludes data files, executables and extra packages"
                    )
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, ValueError) as error:
        if isinstance(error, Denied):
            raise
        raise Denied("invalid or unsupported wheel archive") from error
    if (
        not {module + ".py", module + "/__init__.py"}.intersection(package)
        or set(metadata) != {"METADATA", "WHEEL", "RECORD"}
        or (module + ".py" in package and len(package) != 1)
    ):
        raise Denied("wheel requires one importable module or package and complete metadata")
    headers = BytesParser(policy=policy.default).parsebytes(metadata["METADATA"], headersonly=True)
    wheel = BytesParser(policy=policy.default).parsebytes(metadata["WHEEL"], headersonly=True)
    names = headers.get_all("Name", [])
    if (
        headers.defects
        or wheel.defects
        or len(names) != 1
        or re.sub(r"[-_.]+", "-", str(names[0]).lower()) != module.replace("_", "-")
        or headers.get_all("Version") != [version]
        or headers.get_all("Requires-Dist")
        or headers.get_all("Requires-Python")
        or wheel.get_all("Root-Is-Purelib") != ["true"]
        or wheel.get_all("Tag") != ["py3-none-any"]
    ):
        raise Denied("wheel metadata is outside the supported no-dependency profile")
    return module, version, package


def candidate(directory: Path, artifact: str, sha256: str, lock: str) -> tuple[Fix, str]:
    from .release_policy import LOCK, inventory

    module, version, _ = inspect(directory, artifact, sha256)
    name = module.replace("_", "-")
    locked, findings = inventory([(LOCKFILE, "", lock.encode())])
    matching = [item for item in locked if item["name"] == name]
    if findings or len(matching) != 1 or matching[0]["version"] == version:
        raise Denied("wheel must repair a uniquely pinned dependency at a different version")
    current = matching[0]
    lines = []
    for line in lock.splitlines(keepends=True):
        match = LOCK.fullmatch(line.rstrip("\r\n"))
        if match and re.sub(r"[-_.]+", "-", match[1].lower()) == name:
            lines.append(f"{name}=={version} --hash=sha256:{sha256}\n")
        else:
            lines.append(line)
    return Fix(artifact, sha256, current["version"], name, version), "".join(lines)


def verify(directory: Path, fix: Fix) -> tuple[str, dict[str, bytes]]:
    from .release_policy import fixes, osv, scan_python

    module, version, files = inspect(directory, fix.wheel, fix.sha256)
    if module.replace("_", "-") != fix.name or version != fix.version:
        raise Denied("wheel no longer matches the scoped repair")
    if any(scan_python(path, data, set()) for path, data in files.items()):
        raise Denied("wheel code requires capabilities outside the offline Python profile")
    previous = osv({"name": fix.name, "version": fix.previous, "sha256": fix.sha256})
    if not previous or not all(fix.version in fixes(record, fix.name) for record in previous):
        raise Denied("replacement is not a declared fix for every current advisory")
    if osv({"name": fix.name, "version": fix.version, "sha256": fix.sha256}):
        raise Denied("replacement has known advisories")
    return module, files


def stage(snapshot: Path, module: str, files: dict[str, bytes]) -> None:
    home = snapshot / DIRECTORY
    home.mkdir()
    for path, data in files.items():
        target = home / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    with (snapshot / ENTRY).open("x", encoding="utf-8") as runner:
        runner.write(
            "import importlib, runpy, sys\n"
            f"sys.path.insert(0, '/workspace/{DIRECTORY}')\n"
            f"module = importlib.import_module({module!r})\n"
            f"if not module.__file__.startswith('/workspace/{DIRECTORY}/'):\n"
            "    raise SystemExit(1)\n"
            "runpy.run_path('/workspace/validate.py', run_name='__main__')\n"
        )
