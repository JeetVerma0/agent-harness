"""Guided operator flow through the real sandbox and exact Git candidate."""

from __future__ import annotations

from typing import Any

from test_engineering import MODEL_FIXTURE
from test_local_change import GitFixture

STANDARD_FIXTURE = """
import json
from agent_harness.model_jobs import ModelJobs
previous = ModelJobs.cloud
async def edits(self, job, number, thread, stop):
    if 'feature' not in job.packet:
        return await previous(self, job, number, thread, stop)
    return {
        'plan': {'summary': 'Change coordinated retention values.', 'steps': [
            json.dumps({'path': 'settings.py', 'before': 'return 7', 'after': 'return 9'}),
            json.dumps({'path': 'consumer.py', 'before': 'expected = 7', 'after': 'expected = 9'}),
        ]}, 'usage': {'input': 6000, 'cached': 0, 'output': 125},
    }
ModelJobs.cloud = edits
"""


class GuidedAcceptance(GitFixture):
    def fixture(self, validator: str) -> str:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "settings.py").write_text("def retention():\n    return 7\n")
        (self.root / "consumer.py").write_text("from settings import retention\nexpected = 7\n")
        (self.root / "validate.py").write_text(validator)
        self.git("add", "settings.py", "consumer.py", "validate.py")
        self.git("commit", "-qm", "test: initialize a guided fixture")
        return self.git("rev-parse", "main")

    def authorize_and_build(self, view: dict[str, Any]) -> dict[str, Any]:
        name, model = view["id"], view["model"]
        self.assertIn(
            "error", self.rpc("work-send", id=name, version=model["version"], digest="incorrect")
        )
        sent = self.task("work-send", name, version=model["version"], digest=model["digest"])
        self.assertEqual(sent["phase"], "plan", sent)
        model = sent["model"]
        return self.task(
            "work-build", name, version=model["version"], digest=model["result_digest"]
        )

    def test_fast_automatic_scope_survives_restart_and_requires_exact_review(self) -> None:
        before = self.fixture(
            "import runpy\nassert runpy.run_path('settings.py')['retention']() == 9\n"
        )
        with self.coordinator(bootstrap=MODEL_FIXTURE):
            self.assertIn(
                "Target",
                self.rpc("work-propose", goal="Change settings.py retention", paths="settings.py,")[
                    "error"
                ],
            )
            self.assertIn(
                "relative",
                self.rpc(
                    "work-propose", goal="Change settings.py retention", paths=" ../settings.py "
                )["error"],
            )
            prepared = self.rpc(
                "work-propose", goal="Change retention in settings.py to nine days."
            )["result"]
            self.assertEqual(prepared["model"]["routing"]["mode"], "fast")
            self.assertIn("settings.py", prepared["model"]["routing"]["paths"])
            self.assertNotIn("consumer.py", prepared["model"]["packet"])
            self.assertEqual(len(self.rpc("work-list")["result"]), 1)
        with self.coordinator(bootstrap=MODEL_FIXTURE):
            ready = self.authorize_and_build(self.task("work-show", prepared["id"]))
            self.assertEqual(ready["phase"], "validate")
            validated = self.task("work-validate", prepared["id"])
            self.assertEqual(validated["phase"], "integrate", validated)
            self.assertIn("+    return 9", validated["diff"])
            revision = validated["integration"]
            self.assertIn(
                "error",
                self.rpc(
                    "work-integrate",
                    id=prepared["id"],
                    version=revision["version"],
                    digest="incorrect",
                ),
            )
            committed = self.task(
                "work-integrate",
                prepared["id"],
                version=revision["version"],
                digest=revision["digest"],
            )
            self.assertEqual(committed["phase"], "done")
            self.assertEqual(
                self.git("rev-parse", committed["destination"]),
                committed["integration"]["commit_oid"],
            )
        self.assertEqual(self.git("rev-parse", "main"), before)

    def test_standard_uses_combined_tree_and_rejects_stale_source(self) -> None:
        self.fixture(
            "import sys\nfrom pathlib import Path\nsys.path.insert(0,str(Path.cwd()))\n"
            "from consumer import retention, expected\nassert retention() == expected == 9\n"
        )
        with self.coordinator(bootstrap=MODEL_FIXTURE + STANDARD_FIXTURE):
            prepared = self.rpc(
                "work-propose",
                goal="Implement a retention feature in settings.py and consumer.py.",
                paths="\tsettings.py, consumer.py ",
            )["result"]
            self.assertEqual(prepared["model"]["routing"]["mode"], "standard")
            self.assertEqual(prepared["model"]["routing"]["paths"], ["consumer.py", "settings.py"])
            built = self.authorize_and_build(prepared)
            self.assertTrue(built["workflow"]["manifest"]["combined_validation"])
            validated = self.task("work-validate", prepared["id"])
            self.assertEqual(validated["phase"], "integrate", validated)
            self.assertTrue(validated["integration"]["receipt"]["passed"])
            revision = validated["integration"]
            self.git("commit", "--allow-empty", "-qm", "test: move the fixture base")
            denied = self.rpc(
                "work-integrate",
                id=prepared["id"],
                version=revision["version"],
                digest=revision["digest"],
            )
            self.assertIn("source branch moved", denied["error"])
