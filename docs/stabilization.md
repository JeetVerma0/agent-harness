# Stage 1 stabilization

The audit started from `74c0d07`. The manual expense tracker and its usage figures are observations from a previous user-run project. The new acceptance run used the same natural-language request with a separate disposable project. The original planning evidence and Phase 9 remain untouched.

## Design decisions

| Problem | Verified change |
|---|---|
| npm launcher passed a superficial version check and disconnected inside the sandbox | Supported npm layouts resolve to the native ELF binary relative to the installed package. The pinned CLI and confinement remain required. Doctor uses the app-server handshake, account check without credential refresh, and model catalog. |
| Provider discovery disturbed the offline execution contract | The first regression caught a child process started by plain `serve`. Provider discovery is opt-in for that low-level command. The user-facing `start` launcher explicitly requests it. |
| Small changes needed explicit files and new projects needed invented target names | Fast uses one ranked committed file by default. Larger requests can use the graph, and Full guided requests can propose new paths. Existing edits remain in the approved source scope. The user sees the exact plan and approves before the coordinator builds it. Near-duplicate and unsafe path spellings are rejected at the boundary. |
| Routine work exposed IDs, versions and digests | The guided request derives its stage from the existing durable model job, compiled workflow and integration. The client carries the exact bindings after three deliberate decisions covering the outbound packet, generated edits, and validated diff. Routine deterministic sandbox validation advances without an extra approval. The integration uses a separately created local branch and rejects changed source or destination refs. |
| Provider usage and model assignments were unclear | The requested Codex model and reasoning profile are approval-bound. The broker verifies an override against the provider catalog and checks the thread's reported model and explicit effort. Confirmed fields describe thread negotiation. Local Qwen advice and summaries are separately attributable. Missing post-dispatch usage retains a budget charge. Proven startup failures before dispatch report unknown usage with zero charge. |
| A normal Python app's tests could not resolve a home directory | The validation worker supplies an ephemeral `HOME=/tmp` after clearing the environment. The host home, network and credentials remain outside the sandbox. The same previously failing synthetic candidate then passed. |

## Actual inference

Automatic routing, requirement and dependency graph bookkeeping, patch materialization, Git, test execution, static scans, release gates and integration are deterministic. The guided edit plan uses one configured Codex planning call in the normal case. Specialized patch, review and security nodes do not imply extra model calls. Explicit role-tagged AI requests can use their configured route and model profile. Optional Qwen triage or summarization remains locally bounded. Embeddings use the pinned local embedding model. The harness never uses a model result as authority for approvals, package authorization or signing.

Context and output limits are client-side byte bounds, alongside the fixed per-turn token reservation. A provider can report more than the requested local budget after dispatch. The harness rejects the result and records counters when available. Timeout and attempt limits are separate. Third-party or unmanaged model transports are outside the verified adapter.

## Acceptance observations

The full regression passed 43 tests in 275.317 seconds, including the 240 interruption trials. The final provider diagnostics changes passed all eight focused provider tests. Ruff lint and formatting, strict mypy and JavaScript syntax passed. The 1,000-task offline fixture peaked at 32,828 KiB RSS against its 256 MiB limit.

- Chrome opened a fresh project and submitted the full expense tracker request without file paths. It reviewed the automatically proposed `expense_tracker.py` and `tests/test_expense_tracker.py`, validated and integrated local commit `b1cdeca8f812`. The provider reported 5,901 input and 1,148 output tokens for the successful turn. The earlier failed validation is separate. It was traced to the missing sandbox-local home directory.
- A separate sandbox holdout verified persistence across process invocations, list output, exact totals and the three generated tests. The generated app used SQLite. This confirms local validation, whose result is separate from release signing eligibility. The browser workflow was also checked for horizontal overflow at a 375-pixel viewport.
- The live Codex catalog returned eight visible models on the reference account. A role-tagged architecture turn requested `gpt-6.2-astra` at medium effort and the app-server confirmed both settings. It reported 5,796 input and 67 output tokens. A separate locally routed request confirmed Qwen3:4B and reported 65 input and 10 output tokens. Catalog observations are account-specific.
- Live Fast accepted one automatically retrieved file and passed sandbox validation and local integration. Codex reported 5,883 input and 68 output tokens. A separate live Standard request used the index for two related files and passed combined validation and integration with 5,909 input and 95 output tokens. Focused fixtures also verify restart and stale approval rejection with synthetic provider responses and real Git and sandbox workers. The existing Ollama and provider fixtures cover structured local inference and failure classes. External security auditing remains unverified.

## Manual handoff

Follow the [README](../README.md) with an empty target directory and a private state directory. Keep the terminal running while using the loopback workspace. Review the packet, edits and diff. Check out the completed branch only after the approved commit. After an interruption, restart the workspace and select the request under **Recent requests**. A paused model turn needs a new approval and remaining budget.

Project coordinators use an OS lock. The launcher reuses an existing coordinator and only shuts down those it started. An abandoned lock file has no live lock holder. If a live process holds the lock while the socket is unavailable, inspect and stop that process rather than deleting state. The next successful coordinator startup reconciles its journal and replaces a stale socket.

The six-edit limit stays in place to bound review, packet and output size, graph nodes and validation work. Split a broader request into reviewed batches. Hosted, dependency-backed and other unsupported release profiles remain blocked. No external provider has been added.
