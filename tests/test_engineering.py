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
model_jobs.local_route = lambda packet: {'mode': 'standard', 'input': 75, 'output': 25}

async def cloud(self, job, number, thread, stop):
    if 'new application from scratch' in job.packet:
        return {
            'plan': {'summary': 'Add and test a small application.', 'steps': [
                json.dumps({'path': 'app.py', 'before': '', 'after': 'def answer():\\n    return 42\\n'}),
                json.dumps({'path': 'tests/test_app.py', 'before': '', 'after': (
                    'import unittest\\nfrom app import answer\\n\\n'
                    'class AnswerTest(unittest.TestCase):\\n'
                    '    def test_answer(self):\\n        self.assertEqual(answer(), 42)\\n'
                )}),
            ]},
            'usage': {'input': 6000, 'cached': 100, 'output': 100},
        }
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
    def test_routing_advice_and_one_escalation_share_workflow_budget(self) -> None:
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "settings.py").write_text("def retention():\n    return 7\n")
        self.git("add", "settings.py")
        self.git("commit", "-qm", "test: initialize a routing fixture")
        goal = "Change retention in settings.py to nine days."
        with self.coordinator(bootstrap=MODEL_FIXTURE):
            self.rpc("role-configure", role="orchestrator", route="ollama", tokens=5000)
            route = self.task("engineering-triage", "triage", goal=goal)
            ready = self.task(
                "model-approve", "triage", version=route["version"], digest=route["digest"]
            )
            self.task("model-run", "triage", version=ready["version"])
            args = {"branch": "main", "goal": goal, "paths": "settings.py"}
            self.assertIn(
                "error",
                self.rpc(
                    "engineering-propose",
                    id="short",
                    triage="triage",
                    workflow_tokens=12000,
                    **args,
                ),
            )
            advised = self.task(
                "engineering-propose", "advised", triage="triage", workflow_tokens=24000, **args
            )
            self.assertEqual(advised["routing"]["mode"], "standard")
            self.assertEqual(advised["token_budget"], 23900)
            fast = self.task("engineering-propose", "small", execution="fast", **args)
            ready = self.task(
                "model-approve", "small", version=fast["version"], digest=fast["digest"]
            )
            self.task("model-run", "small", version=ready["version"])
            bigger = self.task(
                "engineering-propose", "bigger", execution="standard", escalate="small", **args
            )
            self.assertEqual(bigger["token_budget"], 17900)
            self.assertIn(
                "error",
                self.rpc(
                    "engineering-propose",
                    id="again",
                    execution="standard",
                    escalate="small",
                    **args,
                ),
            )

    def test_fresh_full_project_with_interdependent_added_files(self) -> None:
        nested = self.root / "unregistered-nested"
        self.cli("init-project", str(nested), project="nested", ok=False)
        self.assertFalse(nested.exists())
        project = self.base / "new"
        self.cli("init-project", str(project), project="new")
        self.git("branch", "deliver", root=project)
        original = self.git("rev-parse", "main", root=project)
        with self.coordinator(project="new", bootstrap=MODEL_FIXTURE):

            def call(operation: str, **fields: str | int) -> object:
                return self.rpc(operation, project="new", **fields).get("result")

            job = call(
                "engineering-propose",
                id="request",
                branch="main",
                execution="auto",
                goal="Compose a new application from scratch with a tested answer function.",
                indexing="skip",
                selection="manual",
                agents="backend",
                paths="app.py,tests/test_app.py",
                task_tokens=12000,
                workflow_tokens=12000,
            )
            assert isinstance(job, dict)
            self.assertEqual(job["routing"]["mode"], "full")
            self.assertEqual(job["routing"]["roles"], ["backend"])
            self.assertEqual(job["token_budget"], 12000)
            approved = call(
                "model-approve", id="request", version=job["version"], digest=job["digest"]
            )
            assert isinstance(approved, dict)
            done = call("model-run", id="request", version=approved["version"])
            assert isinstance(done, dict)
            call(
                "model-accept", id="request", version=done["version"], digest=done["result_digest"]
            )
            draft = call("engineering-draft", id="app", plan="request")
            assert isinstance(draft, dict)
            self.assertTrue(draft["manifest"]["combined_validation"])
            approved = call(
                "workflow-approve", id="app", version=draft["version"], digest=draft["digest"]
            )
            assert isinstance(approved, dict)
            done = call("workflow-run", id="app", version=approved["version"])
            assert isinstance(done, dict)
            self.assertEqual(done["status"], "completed")
            self.assertTrue(
                all(
                    node["artifact"]["passed"] is None
                    for node in done["nodes"]
                    if node["id"].startswith("testing")
                )
            )
            call("integrate-propose", id="release", workflow="app", branch="deliver")
            checked = call("integrate-validate", id="release")
            assert isinstance(checked, dict)
            self.assertEqual(checked["status"], "validated", checked)
            approved = call(
                "integrate-approve",
                id="release",
                version=checked["version"],
                digest=checked["digest"],
            )
            assert isinstance(approved, dict)
            done = call(
                "integrate-apply",
                id="release",
                version=approved["version"],
                message="feat: add a tested application",
            )
            assert isinstance(done, dict)
            self.assertEqual(done["status"], "integrated")
        self.assertEqual(self.git("rev-parse", "main", root=project), original)
        self.git("switch", "deliver", root=project)
        with self.coordinator(project="new", bootstrap=MODEL_FIXTURE):
            follow = self.rpc(
                "engineering-propose",
                project="new",
                id="enhance",
                branch="deliver",
                goal="Add an answer feature to app.py",
                execution="standard",
                indexing="full",
                selection="review",
                agents="backend",
            )
            self.assertIn("result", follow, follow)
            self.assertEqual(follow["result"]["routing"]["indexing"], "full")
            self.assertIn("return 42", follow["result"]["packet"])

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
            overview = self.rpc("dashboard-overview")["result"]
            self.assertEqual(overview["resources"]["id"], "delivery")
            self.assertGreater(overview["resources"]["peak_bytes"], 0)
            self.assertIn(
                "missing-release-signature",
                overview["security"][0]["rules"],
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
