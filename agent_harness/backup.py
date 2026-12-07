"""Authenticated CMS project backups and restore into fresh destinations."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, cast

from .crypto_policy import (
    LEGACY_SUITE,
    PQ_SUITE,
    backup_backend,
    certificate_id,
    legacy_reason,
    suite_from_description,
)
from .git_change import GIT_ENV, MAX_PACK, OID, TASK_REF, Broker, check_object_store, git, git_args
from .store import open_db, overlaps, registered_root
from .workspace import Denied, exclusive, private_directory, project_directory

LIMIT = 256 * 1024**2
FORMAT = "agent-harness-cms-1"
FILE = re.compile(r"(?:manifest\.json|state\.sqlite3|source\.bundle|assets/[a-f0-9]{32}\.pack)")
TOKEN = re.compile(r"[a-f0-9]{32}")


class Asset(TypedDict):
    token: str
    kind: str
    ref: str
    tree: str
    base: str


class Manifest(TypedDict):
    format: str
    assets: list[Asset]
    hashes: dict[str, str]
    head: str
    symbolic: str | None


def run(*args: str, std_in: Path | None = None, std_out: Path | None = None) -> bytes:
    try:
        with (
            std_in.open("rb") if std_in else open(os.devnull, "rb") as source,
            std_out.open("wb") if std_out else open(os.devnull, "wb") as target,
        ):
            result = subprocess.run(
                ["/usr/bin/prlimit", f"--fsize={LIMIT}", "--", *args],
                cwd="/",
                env=GIT_ENV,
                stdin=source,
                stdout=target if std_out else subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=90,
            )
    except (OSError, subprocess.SubprocessError) as error:
        raise Denied(
            "backup operation failed, exceeded limits or could not authenticate"
        ) from error
    return result.stdout or b""


def file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def require_space(path: Path, estimate: int) -> None:
    if estimate > LIMIT or shutil.disk_usage(path).free < 3 * estimate + 64 * 1024**2:
        raise Denied("insufficient space for backup, staging and a second copy")


def cms_description(path: Path, binary: str, *, allow_rsa: bool) -> str:
    with subprocess.Popen(
        [binary, "cms", "-cmsout", "-inform", "DER", "-in", str(path), "-print"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd="/",
        env=GIT_ENV,
    ) as process:
        assert process.stdout is not None
        try:
            description = process.stdout.read(16_384)
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
    return suite_from_description(description, allow_rsa=allow_rsa)


def crypto_event(
    db: sqlite3.Connection, operation: str, target: str, suite: str, reason: str | None
) -> None:
    with db:
        db.execute(
            "INSERT INTO crypto_event(operation,target,suite,reason,timestamp) VALUES(?,?,?,?,?)",
            (operation, target, suite, reason, time.time_ns()),
        )


def revoke_recipient(db: sqlite3.Connection, certificate: Path) -> str:
    recipient = certificate_id(certificate)
    with db:
        db.execute(
            "INSERT OR IGNORE INTO revoked_recipient VALUES (?,?)", (recipient, time.time_ns())
        )
    crypto_event(db, "recipient-revoked", recipient, PQ_SUITE, None)
    return recipient


def asset_sources(db: sqlite3.Connection) -> list[tuple[str, str, str, str, str | None]]:
    rows = db.execute(
        "SELECT workspace, 'work', tree, base, commit_oid FROM local_change WHERE tree IS NOT NULL "
        "UNION ALL SELECT workspace, 'integrate', tree, base, commit_oid FROM integration "
        "WHERE tree IS NOT NULL"
    )
    result = []
    for row in rows:
        token, kind, tree, base, commit = row
        if not TOKEN.fullmatch(token or "") or not OID.fullmatch(tree) or not OID.fullmatch(base):
            raise Denied("invalid backup artifact metadata")
        if commit is not None and not OID.fullmatch(commit):
            raise Denied("invalid backup commit identity")
        result.append((token, kind, tree, base, commit))
    return result


def snapshot_database(db: sqlite3.Connection, destination: Path) -> None:
    with closing(sqlite3.connect(destination)) as snapshot:
        db.backup(snapshot)
        snapshot.execute("PRAGMA foreign_keys=ON")
        timestamp = time.time_ns()
        revocations = (
            ("local_change", "change_event", "change_id", "validated"),
            ("model_job", "model_event", "job", "paused"),
            ("integration", "integration_event", "integration", "validated"),
        )
        with snapshot:
            # The SQLite index may contain dirty overlay text even when Git
            # backs up only committed refs. It is disposable on restore.
            for table in (
                "repo_lex",
                "repo_import",
                "repo_chunk",
                "repo_source",
                "repo_vector",
                "repo_index_state",
                "role_memory",
            ):
                snapshot.execute(f"DELETE FROM {table}")
            for table, events, id_column, state in revocations:
                rows = snapshot.execute(
                    f"SELECT id,version FROM {table} WHERE status='approved'"
                ).fetchall()
                for identifier, version in rows:
                    snapshot.execute(
                        f"UPDATE {table} SET status=?,version=version+1,expires=NULL WHERE id=?",
                        (state, identifier),
                    )
                    snapshot.execute(
                        f"INSERT INTO {events}({id_column},version,status,timestamp) VALUES (?,?,?,?)",
                        (identifier, version + 1, state, timestamp),
                    )
            for (identifier,) in snapshot.execute(
                "SELECT id FROM workflow WHERE status='approved'"
            ).fetchall():
                snapshot.execute(
                    "UPDATE workflow SET status='paused',version=version+1 WHERE id=?",
                    (identifier,),
                )
                snapshot.execute(
                    "INSERT INTO workflow_event(workflow,node,status,timestamp) VALUES(?,NULL,'paused',?)",
                    (identifier, timestamp),
                )
            snapshot.execute("UPDATE remote_effect SET expires=NULL WHERE status!='published'")
        snapshot.execute("VACUUM")


def create_backup(
    db: sqlite3.Connection,
    state: Path,
    source: Path,
    destination: Path,
    recipient: Path,
    legacy: str | None = None,
) -> dict[str, object]:
    if destination.exists() or destination.is_symlink():
        raise Denied("backup destination already exists")
    if not destination.name.endswith(".cms"):
        raise Denied("backup destination must use the .cms extension")
    busy = db.execute(
        "SELECT 1 FROM local_change WHERE status IN ('preparing','validating','committing') "
        "UNION ALL SELECT 1 FROM model_job WHERE status IN ('running','cancelling') "
        "UNION ALL SELECT 1 FROM workflow WHERE status IN ('running','pausing') "
        "UNION ALL SELECT 1 FROM integration WHERE status IN ('preparing','validating','applying')"
    ).fetchone()
    if busy:
        raise Denied("pause active project work before taking a backup")
    metadata = source / ".git"
    if metadata.is_symlink() or not metadata.is_dir() or (metadata / "commondir").exists():
        raise Denied("backup requires a project-local Git object store")
    check_object_store(metadata / "objects")
    destination = destination.absolute()
    if not recipient.is_file() or not destination.parent.is_dir():
        raise Denied("backup requires a recipient certificate and existing output directory")
    reason = legacy_reason(legacy)
    binary = backup_backend(legacy=reason)
    recipient_id = certificate_id(recipient)
    if db.execute(
        "SELECT 1 FROM revoked_recipient WHERE fingerprint=?", (recipient_id,)
    ).fetchone():
        raise Denied("backup recipient has been revoked")
    if reason:
        crypto_event(db, "legacy-export-authorized", recipient_id, LEGACY_SUITE, reason)
    require_space(destination.parent, LIMIT)
    require_space(state, LIMIT)
    with (
        TemporaryDirectory(prefix="backup-", dir=state) as scratch,
        TemporaryDirectory(prefix=".backup-", dir=destination.parent) as output_dir,
    ):
        workspace = Path(scratch)
        files: dict[str, Path] = {}
        assets: list[Asset] = []
        database = workspace / "state.sqlite3"
        snapshot_database(db, database)
        files["state.sqlite3"] = database
        refs = git("-C", str(source), "show-ref", "--head")
        head = git("-C", str(source), "rev-parse", "--verify", "HEAD").decode().strip()
        symbolic_name = (
            git("-C", str(source), "rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
        )
        symbolic = symbolic_name if symbolic_name.startswith("refs/heads/") else None
        bundle = workspace / "source.bundle"
        run(*git_args("-C", str(source), "bundle", "create", "-", "--all", "HEAD"), std_out=bundle)
        if git("-C", str(source), "show-ref", "--head") != refs:
            raise Denied("source refs changed while taking the backup")
        files["source.bundle"] = bundle
        total = sum(path.stat().st_size for path in files.values())
        for token, kind, tree, base, commit in asset_sources(db):
            broker = Broker(state / f"{kind}-{token}")
            tip = broker.original_ref
            pack = workspace / f"{token}.pack"
            revisions = workspace / "revisions"
            revisions.write_text(
                "\n".join(dict.fromkeys([tip, tree, base, *([commit] if commit else [])])) + "\n"
            )
            run(
                *git_args("--git-dir", str(broker.metadata), "pack-objects", "--stdout", "--revs"),
                std_in=revisions,
                std_out=pack,
            )
            total += pack.stat().st_size
            if pack.stat().st_size > MAX_PACK or total > LIMIT:
                raise Denied("backup assets exceed the snapshot limit")
            files[f"assets/{token}.pack"] = pack
            assets.append({"token": token, "kind": kind, "ref": tip, "tree": tree, "base": base})
        manifest: Manifest = {
            "format": FORMAT,
            "head": head,
            "symbolic": symbolic,
            "assets": assets,
            "hashes": {name: file_digest(path) for name, path in files.items()},
        }
        index = workspace / "manifest.json"
        index.write_text(json.dumps(manifest, sort_keys=True))
        files["manifest.json"] = index
        archive = workspace / "plain.tar"
        with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as tar:
            for name, path in sorted(files.items()):
                info = tar.gettarinfo(str(path), arcname=name)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o600
                with path.open("rb") as data:
                    tar.addfile(info, data)
        if archive.stat().st_size > LIMIT:
            raise Denied("backup exceeds the snapshot limit")
        encrypted = Path(output_dir) / "payload.cms"
        run(
            binary,
            "cms",
            "-encrypt",
            "-binary",
            "-aes-256-gcm",
            "-outform",
            "DER",
            "-recip",
            str(recipient.absolute()),
            "-in",
            str(archive),
            "-out",
            str(encrypted),
        )
        suite = cms_description(encrypted, binary, allow_rsa=reason is not None)
        encrypted.chmod(0o600)
        with encrypted.open("rb") as handle:
            os.fsync(handle.fileno())
        os.link(encrypted, destination)
        fd = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        crypto_event(
            db, "backup-created", recipient_id, suite, reason if suite == LEGACY_SUITE else None
        )
        return {
            "bytes": destination.stat().st_size,
            "assets": len(assets),
            "format": FORMAT,
            "suite": suite,
        }


def extract_archive(archive: Path, directory: Path) -> Manifest:
    entries: set[str] = set()
    with tarfile.open(archive, "r:") as tar:
        for member in tar:
            if not FILE.fullmatch(member.name) or member.name in entries or not member.isfile():
                raise Denied("invalid backup archive member")
            if len(entries) >= 1024 or member.size > LIMIT:
                raise Denied("backup member limit exceeded")
            entries.add(member.name)
            target = directory / member.name
            target.parent.mkdir(mode=0o700, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise Denied("backup member is missing")
            with source, target.open("xb") as stream:
                shutil.copyfileobj(source, stream)
    raw = json.loads((directory / "manifest.json").read_text())
    if (
        not isinstance(raw, dict)
        or raw.get("format") != FORMAT
        or raw.keys() != {"format", "assets", "hashes", "head", "symbolic"}
    ):
        raise Denied("unsupported backup manifest")
    manifest = cast(Manifest, raw)
    if not OID.fullmatch(manifest["head"]):
        raise Denied("invalid backup HEAD")
    symbolic = manifest["symbolic"]
    if symbolic is not None:
        if not symbolic.startswith("refs/heads/"):
            raise Denied("invalid backup symbolic HEAD")
        git("check-ref-format", symbolic)
    hashes = manifest["hashes"]
    if set(hashes) != entries - {"manifest.json"} or not {"state.sqlite3", "source.bundle"} <= set(
        hashes
    ):
        raise Denied("backup manifest members differ from the archive")
    if any(file_digest(directory / name) != digest for name, digest in hashes.items()):
        raise Denied("backup member digest failed")
    packs = set()
    for asset in manifest["assets"]:
        if (
            asset.keys() != {"token", "kind", "ref", "tree", "base"}
            or not TOKEN.fullmatch(asset["token"])
            or asset["kind"] not in {"work", "integrate"}
            or not all(OID.fullmatch(asset[key]) for key in ("ref", "tree", "base"))
        ):
            raise Denied("invalid backup artifact")
        name = f"assets/{asset['token']}.pack"
        if name in packs or name not in entries:
            raise Denied("missing or duplicate backup artifact")
        packs.add(name)
    if packs != {entry for entry in entries if entry.startswith("assets/")}:
        raise Denied("unlisted backup artifacts")
    return manifest


def restore_asset(project: Path, directory: Path, asset: Asset) -> None:
    root = project / f"{asset['kind']}-{asset['token']}"
    private_directory(root, create=True)
    broker = Broker(root)
    sha = "sha1" if len(asset["ref"]) == 40 else "sha256"
    git("init", "--bare", "--template=", f"--object-format={sha}", str(broker.metadata))
    run(
        *git_args("--git-dir", str(broker.metadata), "index-pack", "--stdin", "--strict"),
        std_in=directory / f"assets/{asset['token']}.pack",
    )
    broker.entries(asset["tree"], scan=False)
    broker.command("update-ref", TASK_REF, asset["ref"], "0" * len(asset["ref"]))
    broker.command("worktree", "add", str(broker.worktree), "task")
    git("-C", str(broker.worktree), "read-tree", "--reset", "-u", asset["tree"])


def restore_source(directory: Path, source: Path, manifest: Manifest) -> None:
    sha = "sha1" if len(manifest["head"]) == 40 else "sha256"
    git("init", "--template=", f"--object-format={sha}", str(source))
    git(
        "-C",
        str(source),
        "-c",
        "protocol.file.allow=always",
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        str(directory / "source.bundle"),
        "refs/*:refs/*",
    )
    head = manifest["head"]
    symbolic = manifest["symbolic"]
    if symbolic is not None:
        actual = git("-C", str(source), "rev-parse", "--verify", symbolic).decode().strip()
        if actual != head:
            raise Denied("backup source HEAD did not match the restored ref")
        git("-C", str(source), "symbolic-ref", "HEAD", symbolic)
    else:
        git("-C", str(source), "update-ref", "--no-deref", "HEAD", head)
    git("-C", str(source), "read-tree", "--reset", "-u", head)


def no_registered_overlap(state: Path, source: Path) -> None:
    for directory in state.iterdir():
        database = directory / "state.sqlite3"
        if directory.is_symlink() or not directory.is_dir() or not database.is_file():
            continue
        private_directory(directory)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            registered = registered_root(db)
        if registered and overlaps(source, registered[0]):
            raise Denied("restore destination overlaps an existing project")


def restore_backup(
    state: Path, name: str, artifact: Path, key: Path, source: Path, legacy: str | None = None
) -> dict[str, object]:
    reason = legacy_reason(legacy)
    binary = backup_backend(legacy=reason)
    state = state.absolute()
    project = project_directory(state, name)
    source = source.absolute()
    if source.exists() or source.is_symlink() or project.exists() or project.is_symlink():
        raise Denied("restore requires fresh project and source destinations")
    if source.is_relative_to(state) or state.is_relative_to(source):
        raise Denied("restore source and state must be separate")
    info = key.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Denied("restore requires an owner-private recipient key")
    artifact = artifact.absolute()
    if not artifact.is_file() or artifact.stat().st_size > LIMIT:
        raise Denied("invalid or oversized backup")
    private_directory(state, create=True)
    require_space(state, artifact.stat().st_size)
    require_space(source.parent, artifact.stat().st_size)
    with (
        exclusive(state / "registration.lock"),
        TemporaryDirectory(prefix="restore-", dir=state) as name_tmp,
    ):
        no_registered_overlap(state, source.resolve())
        directory = Path(name_tmp)
        archive = directory / "plain.tar"
        suite = cms_description(artifact, binary, allow_rsa=reason is not None)
        run(
            binary,
            "cms",
            "-decrypt",
            "-binary",
            "-inform",
            "DER",
            "-inkey",
            str(key.absolute()),
            "-in",
            str(artifact),
            "-out",
            str(archive),
        )
        try:
            manifest = extract_archive(archive, directory)
        except (OSError, ValueError, TypeError, KeyError, tarfile.TarError) as error:
            raise Denied("authenticated backup has an invalid archive or manifest") from error
        database = directory / "state.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            db.row_factory = sqlite3.Row
            if (
                db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or registered_root(db) is None
            ):
                raise Denied("backup database failed integrity checking")
            expected = {
                (token, kind, tree, base) for token, kind, tree, base, _ in asset_sources(db)
            }
            actual = {(a["token"], a["kind"], a["tree"], a["base"]) for a in manifest["assets"]}
            if expected != actual:
                raise Denied("backup database does not match the artifact manifest")
        # Reserve the final locations. Leave partial restores private for investigation.
        project.mkdir(mode=0o700)
        source.mkdir(mode=0o700)
        restore_source(directory, source, manifest)
        for asset in manifest["assets"]:
            restore_asset(project, directory, asset)
        with closing(sqlite3.connect(database)) as db, db:
            root = source.stat()
            db.execute(
                "UPDATE project SET root=?,device=?,inode=? WHERE id=1",
                (str(source.resolve()), root.st_dev, root.st_ino),
            )
        database.chmod(0o600)
        os.link(database, project / "state.sqlite3")
        with closing(open_db(project)) as restored:
            crypto_event(
                restored, "backup-restored", name, suite, reason if suite == LEGACY_SUITE else None
            )
    return {
        "project": name,
        "source": str(source),
        "assets": len(manifest["assets"]),
        "format": FORMAT,
    }
