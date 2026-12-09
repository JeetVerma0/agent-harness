"""Loopback session enforcement, release readiness and signing evidence."""

from __future__ import annotations

import asyncio
import base64
import http.client
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import patch

from test_local_change import GitFixture
from test_workflow import node

from agent_harness import crypto_policy
from agent_harness.__main__ import request
from agent_harness.crypto_policy import LEGACY_SUITE, suite_from_description
from agent_harness.dashboard import DashboardServer
from agent_harness.release_policy import inventory, osv, scan_python
from agent_harness.workspace import Denied


class DashboardRelease(GitFixture):
    def test_dashboard_shows_persisted_workflow_error_on_failed_task(self) -> None:
        node_js = shutil.which("node")
        if node_js is None:
            self.skipTest("Node.js is required for the dashboard rendering check")
        script = Path(__file__).resolve().parents[1] / "agent_harness" / "dashboard.js"
        subprocess.run(
            [
                node_js,
                "-e",
                r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const elements = new Map();
const makeNode = () => ({textContent: "", replaceChildren(...children) {this.children = children;}});
const document = {
    createElement: makeNode,
    getElementById(id) {
        if (!elements.has(id)) elements.set(id, makeNode());
        return elements.get(id);
    }
};
const source = fs.readFileSync(process.argv[1], "utf8");
const context = vm.createContext({document, sessionStorage: {getItem: () => null}});
vm.runInContext(source.slice(0, source.lastIndexOf("\nstart().catch")), context);
const error = "Model file was 6146 UTF-8 bytes and exceeded the 6144-byte materialization bound";
context.renderWork({
    id: "fixture", phase: "blocked", usage: {},
    model: {routing: {}, error: "Earlier provider warning"},
    workflow: {
        nodes: [{id: "code-tests", status: "failed", artifact: {error}}],
        manifest: {nodes: [{id: "code-tests", role: "testing", dependencies: []}]}
    }
});
assert.ok(elements.get("work-state").textContent.includes("code-tests: " + error));
assert.ok(elements.get("work-nodes").children[1].textContent.includes("code-tests"));
assert.ok(elements.get("work-nodes").children[1].textContent.endsWith(error));
""",
                str(script),
            ],
            check=True,
            timeout=10,
        )

    def test_dashboard_and_cli_share_approval_decisions(self) -> None:
        def rpc(directory: Path, fields: dict[str, str | int]) -> object:
            return asyncio.run(request(directory, fields))

        self.git("init", "-q", "-b", "main", "--template=")
        (self.root / "thing.py").write_text("VALUE = 7\n")
        self.git("add", "thing.py")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "test: add fixture",
        )
        manifest = json.dumps(
            {
                "branch": "main",
                "plan": None,
                "nodes": [
                    node("requirements", "requirements", {"checks": ["A local fixture exists."]})
                ],
            }
        )
        with self.coordinator(), DashboardServer(self.state, rpc, 0) as dashboard:
            self.rpc("index-refresh", branch="main")
            planned = self.task("workflow-submit", "demo-workflow", manifest=manifest)
            server = threading.Thread(target=dashboard.serve_forever, daemon=True)
            server.start()

            def call_http(
                method: str,
                path: str,
                data: object | None = None,
                headers: dict[str, str] | None = None,
            ) -> tuple[int, dict[str, str], object]:
                conn = http.client.HTTPConnection("127.0.0.1", dashboard.server_port, timeout=5)
                try:
                    fields = {"Content-Type": "application/json"} | (headers or {})
                    conn.request(
                        method,
                        path,
                        body=json.dumps(data).encode() if data is not None else None,
                        headers=fields,
                    )
                    result = conn.getresponse()
                    body = result.read()
                    return result.status, dict(result.getheaders()), json.loads(body)
                finally:
                    conn.close()

            try:
                self.assertEqual(call_http("GET", "/projects")[0], 404)
                self.assertEqual(
                    call_http(
                        "POST",
                        "/session",
                        {"token": dashboard.bootstrap},
                        {"Origin": "https://example.invalid"},
                    )[0],
                    403,
                )
                origin = {"Origin": dashboard.origin}
                token = dashboard.bootstrap
                status, headers, body = call_http("POST", "/session", {"token": token}, origin)
                assert isinstance(body, dict)
                self.assertEqual(status, 200)
                self.assertIn("HttpOnly", headers["Set-Cookie"])
                with_cookie = origin | {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
                authorized = with_cookie | {"X-AH-CSRF": body["csrf"]}
                self.assertEqual(call_http("POST", "/session", {"token": token}, origin)[0], 400)
                new = {
                    "op": "workflow-approve",
                    "id": "demo-workflow",
                    "version": planned["version"],
                    "digest": planned["digest"],
                }
                payload = {"project": "demo", "request": new}
                self.assertEqual(call_http("POST", "/rpc", payload, with_cookie)[0], 403)
                bad = new | {"digest": "stale"}
                _, _, denial = call_http(
                    "POST", "/rpc", {"project": "demo", "request": bad}, authorized
                )
                self.assertEqual(
                    denial,
                    self.rpc(
                        "workflow-approve",
                        id="demo-workflow",
                        version=planned["version"],
                        digest="stale",
                    ),
                )
                self.assertEqual(call_http("POST", "/rpc", payload, authorized)[0], 200)
                self.assertEqual(self.task("workflow-show", "demo-workflow")["status"], "approved")
                self.assertEqual(
                    call_http(
                        "POST",
                        "/rpc",
                        {"project": "demo", "request": {"op": "remote-publish"}},
                        authorized,
                    )[0],
                    400,
                )
                self.assertEqual(
                    call_http(
                        "GET", "/projects", headers=authorized | {"Host": "external.invalid"}
                    )[0],
                    403,
                )
                db_path = self.state / "demo" / "state.sqlite3"
                import sqlite3
                from contextlib import closing

                with closing(sqlite3.connect(db_path)) as db, db:
                    for index in range(105):
                        db.execute(
                            "INSERT INTO repo_source VALUES(?,?,?)",
                            (f"m{index}.py", "fixture", f"m{index}"),
                        )
                        db.execute("INSERT INTO repo_import VALUES(?,?)", ("thing.py", f"m{index}"))
                timings = []
                for _ in range(25):
                    start = time.monotonic_ns()
                    _, _, first = call_http(
                        "POST",
                        "/rpc",
                        {"project": "demo", "request": {"op": "dashboard-graph", "after": 0}},
                        authorized,
                    )
                    timings.append((time.monotonic_ns() - start) / 1e6)
                elapsed = sorted(timings)[23]
                assert isinstance(first, dict)
                edges = first["result"]
                self.assertEqual(len(edges["edges"]), 100)
                self.assertTrue(edges["more"])
                _, _, second = call_http(
                    "POST",
                    "/rpc",
                    {
                        "project": "demo",
                        "request": {"op": "dashboard-graph", "after": edges["cursor"]},
                    },
                    authorized,
                )
                assert isinstance(second, dict)
                self.assertEqual(len(second["result"]["edges"]), 5)
                self.assertLess(elapsed, 500)
                print(f"\nDashboard 100-edge authenticated page p95: {elapsed:.2f} ms", flush=True)
            finally:
                dashboard.shutdown()
                server.join(timeout=5)

    def test_release_fails_closed_then_signs_supported_candidate(self) -> None:
        self.git("init", "-q", "-b", "main", "--template=")
        (self.root / "settings.py").write_text("VALUE = 7\n")
        (self.root / "validate.py").write_text(
            'from pathlib import Path\nassert Path("settings.py").read_text() == "VALUE = 9\\n"\n'
        )
        self.git("add", "settings.py", "validate.py")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "test: create candidate",
        )
        self.git("branch", "deliver")
        patch_node = node(
            "edit",
            "backend",
            {
                "path": "settings.py",
                "expected": self.git("rev-parse", "HEAD:settings.py"),
                "replacement": "VALUE = 9\n",
            },
        )
        nodes = [
            patch_node,
            *[
                node(role, role, {"target": "edit"}, "edit")
                for role in ("testing", "review", "security")
            ],
        ]
        manifest = json.dumps({"branch": "main", "plan": None, "nodes": nodes})
        directory = self.base / "keys"
        crypto_policy.keygen(directory)
        with self.coordinator():
            self.rpc("index-refresh", branch="main")
            flow = self.task("workflow-submit", "flow", manifest=manifest)
            flow = self.task(
                "workflow-approve", "flow", version=flow["version"], digest=flow["digest"]
            )
            self.assertEqual(
                self.task("workflow-run", "flow", version=flow["version"])["status"], "completed"
            )
            self.task("integrate-propose", "candidate", workflow="flow", branch="deliver")
            validated = self.task("integrate-validate", "candidate")
            approved = self.task(
                "integrate-approve",
                "candidate",
                version=validated["version"],
                digest=validated["digest"],
            )
            applied = self.task(
                "integrate-apply",
                "candidate",
                version=approved["version"],
                message="fix: update fixture setting",
            )
            self.assertEqual(applied["status"], "integrated")
            blocked = self.task("release-check", "candidate")
            self.assertFalse(blocked["release_ready"])
            self.assertEqual(blocked["findings"][0]["rule"], "missing-release-signature")
            result = self.task(
                "release-check", "candidate", signing_key=str(directory / "issuer.key")
            )
            self.assertTrue(result["release_ready"], result)
            signature = result.pop("signature")
            self.assertEqual(signature["algorithm"], "ML-DSA-65")
            self.assertEqual(result["commit"], applied["commit_oid"])
            receipt = self.base / "report.json"
            receipt.write_text(json.dumps(result, sort_keys=True, separators=(",", ":")))
            sig = self.base / "report.sig"
            sig.write_bytes(base64.b64decode(signature["signature"]))
            key = self.base / "verified.pem"
            key.write_text(signature["public_key"])
            args = (
                "pkeyutl",
                "-verify",
                "-rawin",
                "-pubin",
                "-inkey",
                str(key),
                "-in",
                str(receipt),
                "-sigfile",
                str(sig),
            )
            crypto_policy.run(*args)
            receipt.write_text("changed")
            with self.assertRaises(Denied):
                crypto_policy.run(*args)
            revoked = self.rpc(
                "crypto-revoke-signer", recipient=str(directory / "issuer-public.pem")
            )
            self.assertEqual(revoked["result"]["revoked"], signature["fingerprint"])
            refused = self.rpc(
                "release-check", id="candidate", signing_key=str(directory / "issuer.key")
            )
            self.assertIn("revoked", refused["error"])
            second = self.base / "rotated"
            crypto_policy.keygen(second)
            rotated = self.task(
                "release-check", "candidate", signing_key=str(second / "issuer.key")
            )
            self.assertTrue(rotated["release_ready"])
            self.assertNotEqual(rotated["signature"]["fingerprint"], signature["fingerprint"])


class PolicyAcceptance(GitFixture):
    def test_unknown_cryptographic_capabilities_and_unpinned_packages_are_blocked(self) -> None:
        findings = scan_python("app.py", b"import ssl\nimport bcrypt\neval('1')\n", set())
        self.assertGreaterEqual(
            {item["rule"] for item in findings},
            {"hybrid-tls", "argon2id", "dynamic-or-file-access"},
        )
        dependencies, issues = inventory([("requirements.lock", "", b"requests>=2\n")])
        self.assertFalse(dependencies)
        self.assertEqual(issues[0]["rule"], "unlocked-dependency")
        with (
            patch("agent_harness.release_policy.subprocess.run", side_effect=OSError),
            self.assertRaisesRegex(Denied, "advisory"),
        ):
            osv({"name": "requests", "version": "2.0", "sha256": "0" * 64})

    def test_suite_parser_does_not_accept_mixed_recipients(self) -> None:
        header = (
            b"contentType: id-smime-ct-authEnvelopedData (1.2.840.113549.1.9.16.1.23)\n"
            b"      d.ktri:\n          algorithm: rsaEncryption (1.2.840.113549.1.1.1)\n"
        )
        tail = (
            b"authEncryptedContentInfo:\n        algorithm: aes-256-gcm (2.16.840.1.101.3.4.1.46)\n"
        )
        self.assertEqual(suite_from_description(header + tail, allow_rsa=True), LEGACY_SUITE)
        with self.assertRaises(Denied):
            suite_from_description(header + tail, allow_rsa=False)
        with self.assertRaises(Denied):
            suite_from_description(header + b"      d.ori: \n" + tail, allow_rsa=True)
        with self.assertRaises(Denied):
            suite_from_description(
                header + tail.replace(b"algorithm: aes-256-gcm", b"comment: aes-256-gcm"),
                allow_rsa=True,
            )

    def test_pure_profile_rejects_unapproved_builtin_aliases(self) -> None:
        for source in (b"value = __builtins__\n", b"value = exit\n"):
            results = scan_python("module.py", source, set())
            self.assertIn("unverified-builtin-reference", {item["rule"] for item in results})
        self.assertEqual(
            scan_python("module.py", b"def clamp(value):\n    return max(value, 0)\n", set()), []
        )
