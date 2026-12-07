"""Approval, isolation and recovery for compiled model proposals."""

from __future__ import annotations

from test_local_change import GitFixture

MODEL_FIXTURE = """
import json
from contextlib import nullcontext
from pathlib import Path
from agent_harness import model_jobs
from agent_harness.codex_provider import CodexConfig
from agent_harness.model_jobs import ModelJobs

initialize = ModelJobs.__init__
def configured(self, db, directory, config):
    initialize(self, db, directory, CodexConfig(Path('/fixture'), Path('/fixture')))
ModelJobs.__init__ = configured
model_jobs.exclusive = lambda *args: nullcontext()

async def cloud(self, job, number, thread, stop):
    path = 'validate.py' if 'unapproved validator' in job.packet else 'settings.py'
    assert 'retention' in job.packet
    return {
        'plan': {
            'summary': 'Increase retention to nine days.',
            'steps': [json.dumps({'path': path, 'before': 'return 7', 'after': 'return 9'})],
        },
        'usage': {'input': 6000, 'cached': 100, 'output': 100},
    }
ModelJobs.cloud = cloud
"""


class EngineeringAcceptance(GitFixture):
    def test_compile_review_validate_and_resume(self) -> None:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "settings.py").write_text("def retention():\n    return 7\n")
        (self.root / "validate.py").write_text(
            "import runpy\nassert runpy.run_path('settings.py')['retention']() == 9\n"
        )
        self.git("add", "settings.py", "validate.py")
        self.git("commit", "-qm", "test: initialize engineering fixture")
        self.git("branch", "deliver")
        source = self.git("rev-parse", "main")
        with self.coordinator(bootstrap=MODEL_FIXTURE):
            self.rpc("index-refresh", branch="main")
            self.rpc("role-configure", role="project", route="ollama", tokens=5000)
            self.assertIn(
                "error",
                self.rpc(
                    "engineering-propose", id="bad", branch="main", goal="Set retention to nine"
                ),
            )
            self.rpc("role-configure", role="planning", route="codex", tokens=12000)
            self.task("role-memory-set", "note", role="planning", text="Use days consistently.")
            self.assertEqual(self.task("role-memory-show", "note", role="review")["text"], "")
            for name, goal in (
                ("unsafe", "Set retention through the unapproved validator"),
                ("intent", "Set retention to nine days"),
            ):
                job = self.task(
                    "engineering-propose", name, branch="main", goal=goal, memory="note"
                )
                self.assertIn("Use days consistently.", job["packet"])
                self.assertIn("error", self.rpc("model-run", id=name, version=job["version"]))
                self.assertIn("error", self.rpc("engineering-draft", id="premature", plan=name))
                approved = self.task(
                    "model-approve", name, version=job["version"], digest=job["digest"]
                )
                result = self.task("model-run", name, version=approved["version"])
                self.task(
                    "model-accept", name, version=result["version"], digest=result["result_digest"]
                )
            self.assertIn("error", self.rpc("engineering-draft", id="blocked", plan="unsafe"))
            draft = self.task("engineering-draft", "work", plan="intent")
            self.assertEqual(draft["status"], "proposed")
            self.assertFalse((self.state / "demo" / "worktrees").exists())
            self.assertIn("error", self.rpc("workflow-run", id="work", version=draft["version"]))
            usage = self.rpc("dashboard-overview")["result"]
            self.assertEqual(usage["by_role"][0]["role"], "planning")
            self.assertEqual(usage["by_role"][0]["input"], 12000)
            self.assertEqual(usage["security"], [])
            self.assertEqual(usage["activity"][0]["job"], "work")
        with self.coordinator():
            self.assertEqual(
                self.task("role-memory-show", "note", role="planning")["text"],
                "Use days consistently.",
            )
            self.assertEqual(
                self.task("engineering-draft", "work", plan="intent")["digest"], draft["digest"]
            )
            approved = self.task(
                "workflow-approve", "work", version=draft["version"], digest=draft["digest"]
            )
            complete = self.task("workflow-run", "work", version=approved["version"])
            self.assertEqual(complete["status"], "completed", complete)
            self.task("integrate-propose", "delivery", workflow="work", branch="deliver")
            validated = self.task("integrate-validate", "delivery")
            self.assertEqual(validated["status"], "validated", validated)
            approved = self.task(
                "integrate-approve",
                "delivery",
                version=validated["version"],
                digest=validated["digest"],
            )
            applied = self.task(
                "integrate-apply",
                "delivery",
                version=approved["version"],
                message="fix: set approved retention",
            )
            self.assertEqual(applied["status"], "integrated")
            release = self.task("release-check", "delivery")
            self.assertFalse(release["release_ready"])
            self.assertIn(
                "missing-release-signature",
                self.rpc("dashboard-overview")["result"]["security"][0]["rules"],
            )
        self.assertEqual(self.git("rev-parse", "main"), source)
        self.assertIn("return 9", self.git("show", "deliver:settings.py"))
        other = self.base / "other"
        other.mkdir()
        self.cli("register", str(other), project="other")
        with self.coordinator(project="other"):
            self.assertEqual(
                self.rpc("role-memory-show", project="other", id="note", role="planning")["result"][
                    "text"
                ],
                "",
            )
            self.assertIn(
                "error", self.rpc("engineering-draft", project="other", id="work", plan="intent")
            )
