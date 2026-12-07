# Session checkpoint

The latest status is in [Phase 7 and 8 follow-through](#phase-7-and-8-follow-through). Prior milestone records follow.

Phase 0 is published as `d441dc2`. Phase 1 is published as `c7097b5`. The [README](../README.md) contains clean-profile commands and the acceptance test entry point.

- The coordinator uses a foreground asyncio server, a private Unix socket and one SQLite WAL writer per project. Registration pins the root identity. Linux `openat2` resolves a relative path beneath the pinned root and refuses symlinks and mount crossings.
- The only executable operation is a live file-size read inside the coordinator. The committed running transition serves as its execution intent. Startup can repeat the metadata read if interrupted. The database records one terminal result per operation key. A changed file may produce a different size on the repeated read.
- Phase 1 uses task versions and an OS lock for fencing. Worker leases and external-effect reconciliation belong to later slices. The host owner and state directory parents remain trusted. Support was exercised on Ubuntu x86-64 with Python 3.13.14 and SQLite 3.53.2.
- Four acceptance tests cover clean-profile setup, isolation, path and approval denials, cancellation, the resource gate and 240 SIGKILL trials across six transitions. Recovery preserved committed event prefixes and produced one terminal state per operation key. Run them with `python3 -m unittest discover -s tests -v`. Compilation passed. Static type checking and automated linting await an installed tool.
- The acceptance run measured 25,580 KiB peak coordinator RSS against 256 MiB for 1,000 completed tasks, 3.29 seconds elapsed, 2.79 seconds coordinator CPU and 4,455,976 bytes of SQLite files including live WAL and shared memory.
- The Phase 1 process SIGKILL tests exercise transaction recovery. The later Phase 2 gate verifies namespace and cgroup enforcement for repository subprocesses. Power-loss durability remains unverified.

## Phase 2

The CLI imports an existing local branch into broker-owned Git metadata, prepares a private worktree, and stages a replacement of one existing file. It validates a fresh read-only snapshot with Bubblewrap under a user systemd service. The kernel preflight checks the cgroup limits and a four-CPU scheduler affinity mask. A seccomp rule denies widening that mask. The coordinator records the exact tree and receipt. The user approves that tree before a Conventional Commit is written to the private task ref.

SQLite schema version 2 adds local changes and their events. Restart revokes an interrupted worker's launch permission and stops its service. Commit intent is recorded before advancing the private ref with an expected-old check. An interrupted prepare can be retried with its original operation key. Failed worktrees are retained.

Phase 2 handles existing local branches, regular files and a fixed Python validator. Source ref freshness is checked immediately before advancing the private ref. That check and the private ref update span two repositories. Source integration, repository subprocess output retention, durable storage quotas across accumulated worktrees, and power-loss tests remain outside this slice.

The Phase 2 acceptance run measured 6,602,752 bytes peak sandbox memory for a clean build and 23,785,472 bytes for the process-limit fixture, both within the 2 GiB cgroup cap. The latter consumed 0.319 seconds of worker CPU. The 1,000-task regression run measured 26,208 KiB coordinator peak RSS against 256 MiB, 3.48 seconds elapsed, 2.96 seconds coordinator CPU and 4,472,360 bytes in live SQLite files. The owner subsequently approved Phase 3 and all remaining roadmap slices, subject to sequential validation.

The final `scripts/check` run passed Ruff lint and format checks, strict mypy for 11 sources, and all 12 acceptance tests in 167.932 seconds. This includes the 240 Phase 1 SIGKILL trials.

## Phase 3

The Phase 3 branch adds migration 3, model request approval and plan acceptance, durable attempt IDs and usage, an Ollama adapter and a Codex text-only app-server broker. Work continues from Phase 2 commit `308b4ac`.

The initial loopback capture for Codex 0.174.0 declared zero tools. A synthetic live request then succeeded with 5,768 input and 19 output tokens. A second synthetic plan through the HTTPS allowlist used 5,796 input and 101 output tokens and resumed its saved app-server thread. The user home and repository are outside the provider's mount namespace. The relay permits only `chatgpt.com:443` and `auth.openai.com:443`. Model output is treated as data.

Ollama classified three labeled synthetic inputs correctly. The 1,024-dimensional embedding gave the related pair cosine 0.7766 and the distractor 0.3760. Ollama runs as an external daemon. The harness serializes its own calls and requests 4,096-token CPU inference with model unload between requests. It cannot control other clients of the daemon.

Cloud token limits are admission and acceptance budgets. App-server reported more than 4,000 input tokens for a short packet because the provider adds its own instructions. The broker reserves 12,000 tokens per attempt, reports observed usage when present, and retains the reservation if no reliable counters arrive. Updating the Codex binary requires repeating the compatibility and wire checks.

The CLI live fixture completed a local summary and embedding with 59 input and 15 output tokens in 12.388 seconds. The cloud CLI plan used 5,796 input and 90 output tokens in 6.430 seconds and was accepted by digest. A second cloud CLI turn was cancelled after its turn ID was saved. No usage receipt arrived, so the 12,000-token reservation stayed in its ledger. Model session identifiers are omitted from this public checkpoint.

A separate Ollama probe sampled 3,183,220 KiB peak aggregate daemon and runner RSS, 3,186,108,660 bytes of loaded model allocation and zero reported VRAM. This is a sampled observation against the 8 GiB target, including the daemon and runner. The probe exposed a two-sentence extractive summary. The adapter now constrains the schema to an enumerated set of complete source sentences and rejects other output.

A semantic holdout exposed a second issue after the one-sentence constraint. The generic prompt could quote an incidental sentence instead of the reported incident. The incident-focused prompt passed four labeled synthetic cases with distractors. The previously failed case also passed through the final end-to-end summary and embedding adapter, with 94 input and 14 output tokens.

Phase 3 release gates passed Ruff lint and formatting, strict mypy, 18 tests including the 240 Phase 1 crash trials, and a focused six-test rerun after the incident-prompt correction. The complete regression run took 194.350 seconds. Phase 4 is next.

## Phase 4

Phase 3 is published as `366665e`. Phase 4 was implemented on `phase-4/evaluated-parallel-workflow`. Migration 4 adds revision-scoped index tables, durable workflows and combined-tree integration. The Git broker now allows two host-wide parallel worktree preparations and one repository validation service.

The disposable application proved two preparations overlapped using a thread barrier. After combined validation and digest approval, an injected kill after the destination ref update left the coordinator able to reconcile the commit on restart. Phase 4 also verified blocked dependencies, serialization of same-path work, index updates from dirty files, and refusal to update a checked-out destination.

Warm graph context selection at 10,000 synthetic chunks measured 0.178–0.196 ms p95 across targeted runs, excluding embedding time. A separate six-test run sampled 75,552 KiB peak RSS for the test/coordinator process tree and 1,327,212 KiB for the concurrent Ollama embedding process tree. The combined validator's systemd memory peak was 6,750,208 bytes. Host free swap was unchanged across that sample.

The first full-context generative benchmark call exceeded the local 60-second response deadline. The revised reproducible evaluation checks exact numeric settings through deterministic AST evidence and measures packet tokens using Ollama's embedding tokenizer. Identical packets reuse their observed token count. Hybrid trials include query tokens and amortized indexing tokens. Reproduce with `python3 -m benchmarks.retrieval .agent-harness/benchmarks/phase4.json`.

All 240 paired trials completed. All four modes solved 60 of 60 deterministic setting-resolution tasks. Median input savings were 87.08% lexical, 78.95% graph and 77.34% hybrid against the allowlisted baseline. Hybrid counts include local query and amortized indexing costs. These results measure context selection and local tokenizer counts. They do not estimate Codex billing or generalized implementation accuracy. [Trial evidence](../benchmarks/evidence/phase4.json)

The full regression run passed 23 tests in 226.841 seconds, including 240 Phase 1 SIGKILL trials. After the worker-slot change, 14 focused Git and workflow tests passed in 17.488 seconds. The additional rename, dynamic-import and untrusted-text test also passed. Ruff and strict mypy passed on the milestone. Phase 5 is next.

## Phase 5

Migration 5 adds durable GitHub intents, check receipts and issue snapshots. The protected private fixture passed approved checkpoint creation, live draft recovery without duplicate publication, issue synchronization and exact-head GitHub Actions checks. The protected base remained unchanged.

The OpenSSL CMS AES-256-GCM fixture restored refs, state and the exact candidate into a fresh profile. Tampering was rejected. The final test also revoked pending mutation approvals and verified that the dirty index overlay was absent from the restored database bytes.

The final suite passed 30 tests in 228.497 seconds, with Ruff lint and formatting, strict mypy and the Phase 1 crash matrix. Phase 6 is next.

## Phase 6

The local dashboard uses an expiring capability session and the CLI's coordinator commands. A headless Chrome run opened the one-time link and rendered the synthetic dependency graph. The release assessor binds an offline Python candidate's threat model, static checks, SBOM, dynamic validation and ML-DSA-65 signature to its exact Git revision. Unsupported profiles and missing evidence block readiness. Backup defaults to interoperable ML-KEM-768 CMS with AES-256-GCM. The migration fixture verified explicit RSA recovery, key revocation and signed evidence rotation.

Ruff lint and format, strict mypy and 34 tests passed in 244.008 seconds. The sandbox and crash matrix remain in regression coverage. The authenticated dashboard paging test measures 100 graph edges. Stage 1's engineering audit and paired live standalone comparison are the next gate.

## Stage 1 audit checkpoint

Phases 0–6 are published through `182e400`. The Stage 1 audit passed Ruff lint and formatting, strict mypy, JavaScript syntax checking and all 34 tests in 262.815 seconds. The offline recovery matrix passed all 240 crash trials. The live benchmark completed 60 synthetic pairs using Codex CLI 0.174.0. The harness returned 47 correct plans to standalone Codex's 26, with 22.01% median total-token savings. The runner, configuration and per-turn evidence are versioned in `benchmarks/`.

Read the [engineering audit](stage1-audit.md) for reproduction and open findings. No live benchmark calls are pending. The release assessor supports pure offline Python. Hosted authentication, hash-verified dependency builds with automatic remediation, other runtime profiles and tool-enabled coding benchmarks still need evidence. Stage 2 work has not started. Its first design task is to define an independently testable template and its release evidence profile before introducing another runtime.

## Phase 7

Schema 7 adds project and role provider settings, owner-managed role memory and scoped token budgets. An approved natural-language request can produce a reviewed edit plan and a generated workflow. The existing Git and sandbox gates validate its exact candidate before the owner approves integration. The dashboard shows recent activity, per-role usage, and recorded release findings.

Ruff lint and formatting, strict mypy, JavaScript syntax and all 35 regression tests passed. The suite took 243.077 seconds and included the 240 offline SIGKILL trials. A separate live Codex fixture completed a five-node workflow and a validated commit on a separate branch, using 5,917 input and 76 output tokens. The source branch stayed unchanged. The authenticated 100-edge dashboard test measured 14.70 ms p95. The 1,000-task fixture peaked at 31,656 KiB RSS.

The initial Phase 7 slice is published as `311bc69`.

## Phase 7 and 8 follow-through

An approved request now records Fast, Standard or Full execution with automatic, review or manual edit-role selection. A request can use an incrementally refreshed index or bounded committed-source retrieval. Optional Ollama advice has its own approval and usage receipt. Its charges and any authorized Fast-to-Standard escalation reduce the available workflow budget. Full mode adds explicitly scoped files, then validates interdependent files as a combined candidate. The browser displays activity, role status, resource receipts, indexed revision, dependency edges and release findings.

Schema 8 adds a project-scoped dependency repair record. A locally supplied wheel must match its independent hash, package identity, offline source profile and advisory checks before the exact replacement and the base-owned validator run in the sandbox. A stale or mismatched receipt blocks the commit. The supported deployment profile remains pure offline Python. Release policy 2 adds a validation receipt digest to its attestation and reports observed capability requirements. The default ML-KEM-768/AES-256-GCM and ML-DSA-65 suites remain in force. Raw role memory is removed from portable backup snapshots.

Live synthetic acceptance used one Full Codex turn to create two files and produce an approved commit on a separate branch. Codex reported 5,902 input tokens and 187 output tokens with 9.086 seconds of model latency. The sandbox used 9,650,176 bytes of peak memory. A separate live Qwen triage used 65 input tokens and 10 output tokens. Headless Chrome verified eight authenticated dashboard checks. The routing, dependency and release checks include negative tests for budget exhaustion, out-of-scope edits, hash mismatch, archive traversal, stale evidence, failed base validation and disallowed builtin references.

The full regression run passed 38 tests in 259.704 seconds, including 240 SIGKILL trials. After the last dashboard and release changes, all nine focused dashboard, routing and security tests passed in 13.230 seconds. Ruff lint and formatting, strict mypy and JavaScript syntax passed. The 1,000-task run peaked at 32,600 KiB against the 256 MiB coordinator budget.

Limitations include pinned provider integrations, bounded batches of up to six edits, a restricted dependency artifact profile, no dependency-backed or hosted release signing, and setup verified on the reference host. The latest security assessment used code review and targeted adversarial tests. External security audit and power-loss testing are unverified. Preserve the original planning baseline. Phase 9 and Stage 2 remain on hold.
