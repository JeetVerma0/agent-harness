# Phase 8.5 execution and incident analysis

The guided compiler at `ed9b392` used Codex once to return a plan and executable edit data together. Each step held an entire JSON-encoded edit. Its limits were six steps, 4,096 characters per engineering step, a 240-character summary, a model-specific byte ceiling for the full response, and a separate 4 KiB materialized-file limit. The user-reported error is emitted by the client schema validator after a JSON parse. It does not identify which field breached its limit. The observed 4,096 provider output tokens do not establish a truncation limit.

The subsequent workflow tasks were deterministic patch preparation, review evidence, secret scanning, tests and integration. Role-tagged inference existed outside that guided workflow. A model attempt has one SQLite charge. The reported 10,247 tokens plus a 12,000 unknown charge equals 22,247 against a 24,000 limit. The summarized figures can arise from separate attempts. Without the original job ledger this incident cannot be attributed to specific attempt rows. Code inspection identified two ways a rejected attempt could lose known counters. A byte-bound rejection raised while processing the message, before subsequent usage notifications. An unsuccessful terminal turn raised without attaching any counters already received.

The new execution design retains the bounded single-turn path for compact work. Complex requests get a code-free architecture response, an approval-bound graph with one file owner per task, independent scoped model jobs, and the existing deterministic Git and validation stages. Bound task and output counts at both layers. Keep speculation about provider token ceilings and cost out of routing decisions.

## Execution and authorization

Auto chooses the separate architecture path for guided requests that span frontend and backend responsibilities or explicitly target four or more files. Fast remains a one-file path. A compact Full request can still use one turn. This is a deterministic capacity heuristic, not a provider token estimator. A rejected compact output can propose a separate architecture packet. It carries forward the earlier charge and asks for new approval before sending.

The architecture artifact contains requirements, interface, security and validation text, with one owner for each allowed source path. The coordinator checks dependencies for cycles, rejects duplicate ownership and unauthorized paths, and resolves the role profiles into the approval digest. A dependent turn gets verified artifact names and bounded Python signatures or HTML identifiers after the upstream deterministic gates pass. It also receives the reviewed contract and only its own base-file excerpt where applicable. Provider sessions are independent. No agent sees another agent's transcript.

At most eight implementation file owners, 32 DAG nodes, and 120,000 workflow tokens are allowed. The UI and guided CLI can lower the task and workflow ceilings. Each child reserves 12,000 tokens before dispatch. The compact and manually submitted paths keep the 4 KiB replacement limit. A newly approved hierarchical envelope may bind a 6 KiB per-file ceiling while retaining one file owner per task, the same secret scan, and the same sandbox and exact-revision gates. Previously approved envelopes keep their recorded limit. The provider returns a direct structured edit and cannot invoke tools. Independent deterministic nodes can overlap. AI calls remain serial on a host-wide provider lock. Pausing and resuming do not dispatch a completed child again. A failed turn can consume usage even if it never produced a candidate. Confirmed counters settle the original attempt; missing counters keep the reservation.

The corrective path uses a single revised prompt for oversized or invalid file responses where the approved role allows a second attempt and the envelope still covers its reservation. If exactly one model task remains failed due to its output contract and the current workflow budget covers it, the owner can approve one final attempt for that file. The authorization is bound to the current workflow version and digest, and is recorded in the workflow event ledger. Other failures and combined validation failures stop the workflow. In-place repartitioning of a single large file, automatic test-failure repair, simultaneous cloud turns, provider fallback and autonomous dependency changes are outside this implementation. Dependency checks, combined sandbox validation, exact-revision approval and release policy remain in the existing coordinator.

## Reproduction

Submit the browser task-management request from a fresh project with Auto selected and file scope empty. Authorize the architecture packet, review the file owners and authorize the implementation envelope. After the candidate passes combined validation, inspect the diff and approve the commit to the displayed `harness/*` branch. Independently exercise the generated application on a disposable loopback deployment. The workflow's Git integration does not advance the project's base branch.

The unmodified guided path reproduced a stall on that exact input at the 90-second provider deadline, with a 12,000-token conservative charge and no reported counters. Early hierarchy attempts exposed more specific issues. A schema accepted document-shaped metadata but the broker's first architecture limit was too narrow. Two implementation responses exceeded the summary limit. JSON embedded inside strings made some edit responses invalid. The thread also told the provider to return a plan even for implementation turns, resulting in prose in the source field. The separate implementation schema and thread instruction address those causes without raising the existing source-edit size limit.

A subsequent run resumed after a real coordinator shutdown. Four completed file owners were reused and the interrupted frontend turn was reconciled. The bounded server attempt and its correction returned 5,359 and 4,741 UTF-8 bytes, which exceeded the existing 4 KiB materialization limit. Both attempts kept their reported usage. The planner now allocates separate tasks for input validation and transport in multi-endpoint HTTP applications.

A separate 4 KiB run split input validation from transport. Its two transport artifacts still exceeded the file limit at 5,972 and 4,811 UTF-8 bytes. The larger per-file allowance is limited to reviewed, decomposed workflows. Deterministic regression materializes and validates a file exceeding the compact allowance while rejecting raw submission of the model-task envelope.

## Live acceptance evidence

The exact browser task-manager request completed through the dashboard on a fresh project. Auto used one architecture turn and seven independently scoped implementation tasks. Review and security checks, combined validation, and Git integration were deterministic. One transport response and two test responses exceeded their file limits. The owner authorized a final correction for the test file. All six completed application files were retained. All five generated application tests passed in an isolated repeat of the committed validator. The combined coordinator receipt recorded 15,839,232 bytes peak memory and 0.591 seconds CPU.

The fixture commit was `43bda682fcf0` on the approved local destination branch. The source branch stayed at its original revision. Chrome exercised creation, editing, deletion, priorities, completion, search, combined filters, mobile sizing and persistence after server restart. All six application files exercised in Chrome matched the integrated tree byte for byte. A separate API request confirmed malformed input returned HTTP 400. Inspection found four SQLite calls supplying bound value parameters.

Codex confirmed `gpt-6.2-sol` for all calls in this run. The harness sent 1,453–2,048 bytes per request. Reported input counts include provider-side overhead. Cached tokens are a subset of input. The total of 395.896 seconds is summed provider-attempt latency, excluding owner review and interruptions.

| Task | Calls | Input | Output | Cached input | Provider seconds |
| --- | ---: | ---: | ---: | ---: | ---: |
| Architecture | 1 | 6,046 | 986 | 0 | 25.737 |
| Request parsing | 1 | 6,438 | 1,266 | 0 | 36.939 |
| Storage | 1 | 6,268 | 750 | 4,480 | 21.393 |
| HTML | 1 | 6,235 | 672 | 0 | 19.741 |
| CSS | 1 | 6,258 | 1,165 | 0 | 29.108 |
| Browser JavaScript | 1 | 6,273 | 1,494 | 0 | 35.964 |
| HTTP transport | 2 | 12,597 | 4,142 | 0 | 93.696 |
| Application tests | 3 | 18,842 | 5,824 | 0 | 133.318 |
| **Total** | **11** | **68,957** | **16,299** | **4,480** | **395.896** |

This run charged 85,256 reported tokens against 120,000 authorized tokens. It ended with no outstanding reservations or unknown charges. Earlier failed runs are excluded from this table. Those attempts are retained separately. The observed cost does not establish a token-efficiency improvement over a standalone coding agent.

The expense tracker stayed on one compact turn. The dashboard discovered two files, validated them and integrated fixture commit `b8433b074c46`. The provider reported 5,895 input and 1,281 output tokens, for 7,176 total, versus the earlier single observation of 7,181. Four generated tests passed under isolation. An independent CLI check confirmed adding and listing expenses, exact totals and persistence across separate invocations. These two observations are not a comparative benchmark.

Fast mode used one turn and scoped one existing file. Its sandbox ran the targeted assertion and approved fixture commit `23daaee851ac`. Standard mode used graph retrieval, one compact turn and two related files. Its combined validator exercised both and fixture commit `32e9359ec0b4` preserved the base branch. Live requests in this slice used one configured cloud model. The role profile and approval checks were also exercised with a deterministic provider fixture, including binding a distinct reasoning setting for the testing role. No second cloud model or local implementation model was used in the live task-manager run.

The final repository gate passed 46 tests in 290.281 seconds, including the offline interruption matrix, scoped repair with crash recovery, sandbox and project isolation, stale approvals, dependency and release policy checks, and provider accounting. Ruff lint and formatting, strict mypy over 41 source files, and the dashboard JavaScript syntax check passed. The 1,000-task offline regression recorded 33,064 KiB peak coordinator RSS, 6.76 seconds elapsed, 5.75 seconds CPU and 4,701,736 bytes of SQLite state and live auxiliary files.

## Materialization hotfix

A fresh-clone task-manager run completed six application files and exhausted all three test-file attempts at the 6,144-byte bound. The planner requested 3,500-byte files, but the implementation prompts did not share that target. The last correction contained competing size targets, the provider parser checked the encoded response rather than decoded file size, and the dashboard task row consulted the model job error even when that job succeeded and the workflow later rejected the file.

The architecture now asks for distinct test file owners and dependencies when tests can be divided within the existing task cap. Initial implementation targets 3,500 UTF-8 bytes. Size corrections target 3,000 and 2,500 bytes, carry the prior failure, and suggest compact fixtures and table-driven cases. The approved hard ceiling stays fixed. The provider parser checks decoded edit bytes, and the coordinator checks the assembled file before Git preparation. The dashboard displays the persisted node ID and exact error. The previous approved packet and its usage receipt remain bound to its attempt after restart.

The exhausted workflow needs a fresh request and reviewed plan. Reopening it preserves its six completed artifacts, error and usage history. Another attempt or a split into new file owners requires new authorization. The hotfix keeps the existing retry cap and does not reopen exhausted requests.

The hotfix passed 19 focused tests and the full suite ran 49 tests in 320.422s successfully. Ruff lint and formatting, strict mypy, and dashboard JavaScript syntax checks passed. Size-retry tests used deterministic responses.
