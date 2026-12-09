"""Reviewed architecture, bounded task recovery and real Git integration."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, cast

from test_engineering import MODEL_FIXTURE
from test_local_change import GitFixture

TASK_MANAGER = (
    "Build a browser-based task management application with a responsive dashboard, task creation, "
    "editing, deletion, priority levels, completion status, search, filtering and persistent SQLite "
    "storage. Use Python for the backend and HTML, CSS and JavaScript for the frontend. Include input "
    "validation, secure database queries and automated tests."
)

IMPLEMENTATION = r"""
import json
from agent_harness.codex_provider import ProviderStopped
from agent_harness.model_jobs import ModelJobs

async def cloud(self, job, number, thread, stop):
    binding = json.loads(self.role(job.id).scope)
    usage = {'input': 120, 'cached': 20, 'output': 8}
    if binding['artifact'] == 'architecture':
        steps = [{'requirements': 'A modular fixture.', 'interfaces':'Each module owns a value.',
                  'security':'Use only the standard library.', 'validation':'Check six values.'}]
        for i in range(6):
            steps.append({'id': f'file{i}', 'path':f'piece{i}.py', 'needs':[] if not i else [f'file{i-1}'],
                          'contract':f'Define value() returning {i}.'})
        steps.append({'id':'test', 'path':'tests/test_all.py', 'needs':['file5'],
                      'contract':'Use unittest to verify piece5.value() is five.'})
    else:
        node = binding['node']
        if node == 'code-test' and binding['generation']['effort'] != 'medium':
            raise AssertionError('the testing role profile was not used')
        if node == 'code-file1' and 'piece0.py: value()' not in job.packet:
            raise AssertionError('the checked dependency contract was not supplied')
        if node == 'code-file1' and binding['variant'] == 0:
            raise ProviderStopped('provider output exceeded the packet bound', usage)
        if node == 'code-test':
            target = 'tests/test_all.py'
            code = "import unittest\nfrom piece5 import value\nclass Check(unittest.TestCase):\n    def test_value(self): self.assertEqual(value(),5)\n"
            if binding['variant'] < 2:
                code += '# oversized test fixture\n' * 260
        else:
            i = int(node[-1])
            target = f'piece{i}.py'
            code = f'def value():\n    return {i}\n'
            if i == 5:
                code += '# large fixture line\n' * 220
        steps = [{'path':target,'before':'','after':code}]
    return {'plan':{'summary':'Use bounded implementation tasks.', 'steps':[json.dumps(step) for step in steps]},
            'usage':usage}

ModelJobs.cloud = cloud
"""

INTERRUPT = """
import os
import signal
from agent_harness.workflow import Workflow
state = Workflow.node_state
def terminate(self, name, node, status, artifact=None):
    state(self,name,node,status,artifact)
    if node == 'code-file0' and status == 'completed':
        os.kill(os.getpid(), signal.SIGKILL)
Workflow.node_state = terminate
"""


class HierarchyAcceptance(GitFixture):
    def wait(self, name: str, state: str, *, project: str) -> dict[str, Any]:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            report = cast(dict[str, Any], self.rpc("work-show", project=project, id=name)["result"])
            if report["phase"] == state:
                return report
            if report["phase"] == "blocked":
                self.fail(str(report))
            time.sleep(0.05)
        self.fail(f"Workflow did not reach {state}")

    def test_seven_files_reuse_completed_task_and_account_for_output_rejection(self) -> None:
        project = "hierarchy"
        home: Path = self.base / "fresh"
        self.cli("init-project", str(home), project=project)
        initial = self.git("rev-parse", "main", root=home)
        fixture = MODEL_FIXTURE + IMPLEMENTATION
        with self.coordinator(project=project, bootstrap=fixture + INTERRUPT) as process:
            self.assertNotIn(
                "error", self.rpc("role-model", project=project, role="testing", effort="medium")
            )
            prepared = self.rpc("work-propose", project=project, goal=TASK_MANAGER)["result"]
            name = prepared["id"]
            self.assertEqual(prepared["model"]["routing"]["artifact"], "architecture")
            model = prepared["model"]
            sent = self.rpc(
                "work-send",
                project=project,
                id=name,
                version=model["version"],
                digest=model["digest"],
            )["result"]
            self.assertEqual(sent["phase"], "plan")
            self.assertEqual(len(sent["model_tasks"]), 7)
            self.assertEqual(sent["envelope"]["inference"]["file_bytes"], 6144)
            self.assertIn(
                "error",
                self.rpc(
                    "workflow-submit",
                    project=project,
                    id="forged",
                    manifest=json.dumps(sent["envelope"]),
                ),
            )
            self.assertIn(
                "error",
                self.rpc(
                    "work-build",
                    project=project,
                    id=name,
                    version=sent["model"]["version"],
                    digest=sent["model"]["result_digest"],
                ),
            )
            self.rpc(
                "work-build",
                project=project,
                id=name,
                version=sent["model"]["version"],
                digest=sent["approval"],
            )
            self.assertEqual(process.wait(timeout=10), -9)
        with self.coordinator(project=project, bootstrap=fixture):
            paused = self.rpc("work-show", project=project, id=name)["result"]
            self.assertEqual(paused["phase"], "resume-build")
            self.assertEqual(paused["usage"]["attempts"], 2)
            workflow = paused["workflow"]
            self.rpc(
                "work-build",
                project=project,
                id=name,
                version=workflow["version"],
                digest=workflow["digest"],
            )
            pending_repair = self.wait(name, "repair", project=project)
            workflow = pending_repair["workflow"]
            self.assertIn(
                "error",
                self.rpc(
                    "work-repair",
                    project=project,
                    id=name,
                    version=workflow["version"] - 1,
                    digest=workflow["digest"],
                ),
            )
            self.rpc(
                "work-repair",
                project=project,
                id=name,
                version=workflow["version"],
                digest=workflow["digest"],
            )
            ready = self.wait(name, "validate", project=project)
            usage = ready["usage"]
            self.assertEqual(usage["attempts"], 11)
            self.assertEqual(usage["charged"], 11 * 128)
            self.assertEqual(usage["cached"], 11 * 20)
            self.assertEqual(usage["unknown"], 0)
            revisions = ready["model_tasks"]
            self.assertEqual(
                len(next(row for row in revisions if row["node"] == "code-file0")["attempts"]), 1
            )
            self.assertEqual(
                len(next(row for row in revisions if row["node"] == "code-file1")["attempts"]), 2
            )
            validated = self.rpc("work-validate", project=project, id=name)["result"]
            self.assertEqual(validated["phase"], "integrate", validated)
            receipt = validated["integration"]
            committed = self.rpc(
                "work-integrate",
                project=project,
                id=name,
                version=receipt["version"],
                digest=receipt["digest"],
            )["result"]
            self.assertEqual(committed["phase"], "done")
            self.assertEqual(
                len(
                    self.git(
                        "diff", "--name-only", f"main..{committed['destination']}", root=home
                    ).splitlines()
                ),
                7,
            )
        self.assertEqual(self.git("rev-parse", "main", root=home), initial)
        with closing(sqlite3.connect(self.state / project / "state.sqlite3")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM integration WHERE commit_oid IS NOT NULL"
                ).fetchone()[0],
                1,
            )

    def test_architecture_rejects_duplicate_file_ownership_before_any_child(self) -> None:
        project = "hierarchy"
        self.cli("init-project", str(self.base / "fresh"), project=project)
        fixture = MODEL_FIXTURE + IMPLEMENTATION.replace("f'piece{i}.py'", "'same.py'")
        with self.coordinator(project=project, bootstrap=fixture):
            prepared = self.rpc("work-propose", project=project, goal=TASK_MANAGER)["result"]
            model = prepared["model"]
            result = self.rpc(
                "work-send",
                project=project,
                id=prepared["id"],
                version=model["version"],
                digest=model["digest"],
            )["result"]
            self.assertEqual(result["phase"], "blocked")
            self.assertIn("conflicting file owners", result["envelope_error"])
            self.assertEqual(result["usage"]["attempts"], 1)
