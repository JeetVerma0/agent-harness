"""OpenSSL-backed cryptographic policy and explicit legacy exceptions."""

from __future__ import annotations

import grp
import hashlib
import os
import pwd
import re
import shutil
import stat
import subprocess
from pathlib import Path

from .sensitive import SECRET
from .workspace import Denied

PQ_SUITE = "CMS-ML-KEM-768-AES-256-GCM"
LEGACY_SUITE = "CMS-RSA-AES-256-GCM"
ML_KEM_768 = "2.16.840.1.101.3.4.4.2"
AES_256_GCM = "2.16.840.1.101.3.4.1.46"
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "OPENSSL_CONF": "/dev/null"}


def openssl() -> str:
    setting = os.environ.get("AGENT_HARNESS_OPENSSL")
    name = setting or shutil.which(
        "openssl",
        path=os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry)),
    )
    if not name or not Path(name).is_absolute():
        raise Denied("configure an absolute trusted OpenSSL executable")
    try:
        binary = Path(name).resolve(strict=True)
        info = binary.stat()
    except OSError as error:
        raise Denied("OpenSSL executable is unavailable") from error
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o002
        or info.st_uid not in {0, os.getuid()}
    ):
        raise Denied("OpenSSL executable must be trusted and owner-controlled")
    if info.st_mode & 0o020:
        owner = pwd.getpwuid(os.getuid()).pw_name
        if (
            info.st_uid != os.getuid()
            or info.st_gid != os.getgid()
            or (set(grp.getgrgid(info.st_gid).gr_mem) - {owner})
        ):
            raise Denied("OpenSSL executable is writable by a shared group")
    return str(binary)


def run(*args: str, data: bytes | None = None) -> bytes:
    try:
        return subprocess.run(
            [openssl(), *args],
            input=data,
            stdin=subprocess.DEVNULL if data is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=ENV,
            timeout=15,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise Denied("OpenSSL refused the requested operation") from error


def backup_backend(*, legacy: str | None) -> str:
    binary = openssl()
    if legacy is None:
        version = run("version").decode("ascii", "replace")
        match = re.match(r"OpenSSL (\d+)\.(\d+)\.", version)
        if not match or tuple(map(int, match.groups())) < (3, 6):
            raise Denied("ML-KEM CMS requires OpenSSL 3.6 or newer")
    return binary


def legacy_reason(reason: str | None) -> str | None:
    if reason is not None and (
        not 12 <= len(reason.strip()) <= 240
        or any(ord(char) < 32 for char in reason)
        or SECRET.search(reason.encode())
    ):
        raise Denied("legacy override requires a specific non-sensitive authorization reason")
    return reason


def suite_from_description(description: bytes, *, allow_rsa: bool) -> str:
    if (
        b"contentType: id-smime-ct-authEnvelopedData (1.2.840.113549.1.9.16.1.23)"
        not in description
    ):
        raise Denied("unsupported or unauthenticated backup envelope")
    recipients, marker, content = description.partition(b"authEncryptedContentInfo:")
    if not marker:
        raise Denied("backup envelope metadata is missing")
    header = content.split(b"encryptedContent:", 1)[0]
    if re.findall(rb"^[ \t]*algorithm:[^\r\n]*\(([\d.]+)\)[ \t]*\r?$", header, re.MULTILINE) != [
        AES_256_GCM.encode()
    ]:
        raise Denied("backup requires AES-256-GCM")
    kinds = re.findall(rb"^ {6}d\.([a-z]+):", recipients, flags=re.MULTILINE)
    if kinds == [b"ori"] and f"({ML_KEM_768})".encode() in recipients:
        return PQ_SUITE
    if (
        kinds == [b"ktri"]
        and allow_rsa
        and any(oid in recipients for oid in (b"(1.2.840.113549.1.1.1)", b"(1.2.840.113549.1.1.7)"))
    ):
        return LEGACY_SUITE
    raise Denied(
        "backup requires a single ML-KEM-768 recipient or explicit legacy RSA authorization"
    )


def certificate_id(path: Path) -> str:
    return hashlib.sha256(run("x509", "-in", str(path.absolute()), "-outform", "DER")).hexdigest()


def keygen(directory: Path) -> str:
    directory = directory.absolute()
    backup_backend(legacy=None)
    directory.mkdir(mode=0o700)
    kem = directory / "recipient.key"
    signer = directory / "issuer.key"
    public = directory / "recipient-public.pem"
    certificate = directory / "recipient.pem"
    run("genpkey", "-algorithm", "ML-KEM-768", "-out", str(kem))
    run("genpkey", "-algorithm", "ML-DSA-65", "-out", str(signer))
    run("pkey", "-in", str(kem), "-pubout", "-out", str(public))
    run("pkey", "-in", str(signer), "-pubout", "-out", str(directory / "issuer-public.pem"))
    run(
        "x509",
        "-new",
        "-key",
        str(signer),
        "-force_pubkey",
        str(public),
        "-subj",
        "/CN=Agent Harness Backup Recipient",
        "-days",
        "365",
        "-out",
        str(certificate),
    )
    return certificate_id(certificate)
