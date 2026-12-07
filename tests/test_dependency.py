"""Hash checks and validation of a dependency fix inside the real worker."""

from __future__ import annotations

import hashlib
import zipfile
from contextlib import closing
from pathlib import Path

from test_local_change import GitFixture

from agent_harness.store import open_db

ADVISORY_FIXTURE = """
from agent_harness import release_policy
def advisory(dependency):
    if dependency['version'] == '2.0':
        return []
    return [{'id': 'FIXTURE-1', 'affected': [{
        'package': {'name': 'fixturelib', 'ecosystem': 'PyPI'},
        'ranges': [{'events': [{'fixed': '2.0'}]}],
    }]}]
release_policy.osv = advisory
"""


class DependencyAcceptance(GitFixture):
    def wheel(self, location: Path, source: str, *, extra: str = "") -> str:
        with zipfile.ZipFile(location, "w") as wheel:
            wheel.writestr("fixturelib.py", source)
            wheel.writestr("fixturelib-2.0.dist-info/METADATA", "Name: fixturelib\nVersion: 2.0\n")
            wheel.writestr(
                "fixturelib-2.0.dist-info/WHEEL", "Root-Is-Purelib: true\nTag: py3-none-any\n"
            )
            wheel.writestr("fixturelib-2.0.dist-info/RECORD", "")
            if extra:
                wheel.writestr(extra, "")
        return hashlib.sha256(location.read_bytes()).hexdigest()

    def test_repair_needs_scope_artifact_rescan_and_passing_base_validator(self) -> None:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "requirements.lock").write_text(f"fixturelib==1.0 --hash=sha256:{'0' * 64}\n")
        (self.root / "validate.py").write_text(
            "from fixturelib import answer\nassert answer() == 42\n"
        )
        self.git("add", "requirements.lock", "validate.py")
        self.git("commit", "-qm", "test: pin the vulnerable fixture")
        inbox = self.state / "demo" / "wheel-inbox"
        inbox.mkdir(mode=0o700)
        wheel = inbox / "fixturelib-2.0-py3-none-any.whl"
        args: dict[str, str | int] = {"branch": "main", "wheel": wheel.name, "query_osv": 1}
        with self.coordinator(bootstrap=ADVISORY_FIXTURE):
            malformed = self.wheel(wheel, "def answer():\n    return 42\n", extra="../other.py")
            self.assertIn(
                "error", self.rpc("change-remediate", id="escape", sha256=malformed, **args)
            )
            incorrect = self.wheel(wheel, "def answer():\n    return 41\n")
            failed = self.task("change-remediate", "bad", sha256=incorrect, **args)
            self.assertEqual(failed["status"], "prepared")
            result = self.task("change-validate", "bad")
            self.assertEqual(result["status"], "validation_failed")
            digest = self.wheel(wheel, "def answer():\n    return 42\n")
            self.assertIn(
                "error", self.rpc("change-remediate", id="wrong", sha256="a" * 64, **args)
            )
            self.assertIn(
                "error",
                self.rpc(
                    "change-remediate",
                    id="no-egress",
                    branch="main",
                    wheel=wheel.name,
                    sha256=digest,
                ),
            )
            current = self.git("rev-parse", "main:requirements.lock")
            self.assertIn(
                "error",
                self.rpc(
                    "change-prepare",
                    id="unscoped",
                    branch="main",
                    path="requirements.lock",
                    expected=current,
                    replacement="fixture changes",
                ),
            )
            proposed = self.task("change-remediate", "repair", sha256=digest, **args)
            self.assertIn(
                "error",
                self.rpc(
                    "change-approve",
                    id="repair",
                    version=proposed["version"],
                    tree=proposed["tree"],
                ),
            )
            original = wheel.read_bytes()
            wheel.write_bytes(b"tampered")
            refused = self.task("change-validate", "repair")
            self.assertIn("hash", refused["error"])
            wheel.write_bytes(original)
        with self.coordinator(bootstrap=ADVISORY_FIXTURE):
            validated = self.task("change-validate", "repair")
            self.assertEqual(validated["status"], "validated", validated)
            self.assertEqual(validated["receipt"]["dependency_sha256"], digest)
            self.assertEqual(validated["receipt"]["dependency_tree"], validated["tree"])
            with closing(open_db(self.state / "demo")) as db, db:
                db.execute(
                    "UPDATE local_change SET receipt=json_set(receipt,'$.dependency_observed',0) "
                    "WHERE id='repair'"
                )
            self.assertIn(
                "fresh verified evidence",
                self.rpc(
                    "change-approve",
                    id="repair",
                    version=validated["version"],
                    tree=validated["tree"],
                )["error"],
            )
            validated = self.task("change-validate", "repair")
            self.assertEqual(validated["status"], "validated", validated)
            approved = self.task(
                "change-approve", "repair", version=validated["version"], tree=validated["tree"]
            )
            result = self.task(
                "change-commit",
                "repair",
                version=approved["version"],
                message="fix: remediate the locked fixture",
            )
            self.assertEqual(result["status"], "committed")
        self.assertEqual(self.git("rev-parse", "main:requirements.lock"), current)
