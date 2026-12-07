# Stage 1 engineering audit

This audit records the planning baseline at commit `972f993`. See the [session checkpoint](checkpoint.md) for the later Phase 7 and Phase 8 implementation and acceptance results. The planning evidence remains the baseline.

## Architecture and supported use

Each active project has one coordinator, private SQLite state and an OS lock. CLI and authenticated loopback dashboard operations use the same Unix-socket commands. Workflow nodes have explicit contracts, dependency edges, bounded worktree effects, durable evidence and approvals. Retrieval uses revision-scoped lexical and symbol indexes, import edges and optional local embeddings. Unsupported dynamic dependencies remain unresolved. The Git broker assembles and validates an exact candidate tree before a compare-and-swap integration. A separate GitHub broker creates checkpoint branches and draft PRs after scoped approval.

The current cloud route uses the installed Codex app-server for compact plans and the local Ollama route for grounded incident summaries and embeddings. Role implementations favor deterministic operations where a model adds no demonstrated benefit. Runtime OpenAI and GitHub trust stays with those providers. See the [architecture](architecture.md) and the [default security policy](security-policy.md).

## Verified engineering and security evidence

Measurements ran on the target i7-13700H host with 20 logical CPUs and 31,923,880 KiB of RAM visible to Linux. The validation runtime used Python 3.13.14 and Git 2.53.0.

| Observation | Evidence |
|---|---|
| Functional regressions and types | The final `scripts/check` run passed all 34 tests in 262.815 seconds, Ruff lint and formatting for 40 files, and strict mypy for 30 source files. A separate Phase 6 headless Chrome run rendered the authenticated dashboard and a synthetic dependency edge. |
| Recovery | All 240 offline SIGKILL trials passed in the regression suite. Independent tests reconciled an applied Git ref and a remote draft after an interrupted acknowledgment. The GitHub fixture kept its protected base unchanged. |
| Isolation | The sandbox denied host files, host loopback and attempts to widen CPU affinity. Process limits, cancellation and scoped workspaces were verified. Release checks reject an unsupported application profile or missing trusted evidence. |
| Default cryptography | ML-KEM-768 CMS with AES-256-GCM round-tripped with OpenSSL 3.6. RSA migration required explicit authorization. ML-DSA-65 verified a signed report, rejected tampering, and passed rotation and revocation tests. Standalone host probes signed and verified SLH-DSA-SHA2-128s and Argon2id fixtures. These two capabilities are outside the deployed feature set because the supported release profile has no password storage or long-lived signing requirement. |
| Vulnerability database snapshot | On December 7, 2026, OSV returned no matching advisories for the seven pinned public Python development packages. A positive control for `requests==2.31.0` returned six records over enforced hybrid TLS. This scope excludes the OS, non-Python tools, deployed applications and undisclosed vulnerabilities. [Recorded queries](../benchmarks/evidence/stage1-dev-advisories.json) |
| Resource envelope | The final 1,000-task coordinator run peaked at 31,636 KiB RSS against the 256 MiB limit, with 7.46 seconds elapsed, 6.49 CPU seconds and 4,660,776 live SQLite bytes. The isolation fixture peaked at 23,498,752 bytes against its 2 GiB limit. The authenticated 100-edge dashboard API measured 14.53 ms p95 and the warm 10,000-chunk graph query measured 0.092 ms p95. Phase 6's reference PQ backup measured 236,895 bytes, 0.239 seconds to export and 0.616 seconds to restore. |
| Repository retrieval | All four modes retrieved the gold file and resolved 60 of 60 source-evidence cases across 240 trials. The lexical, graph and hybrid modes limit selection to ten chunks, giving each 60 of 60 gold-file hits at that limit. This is a file-level measure on synthetic data. Median packet-token savings were 87.08% lexical, 78.95% graph and 77.34% hybrid. Hybrid includes local query and amortized indexing costs. These were embedding-tokenizer observations. [Trial evidence](../benchmarks/evidence/phase4.json) |

## Standalone Codex comparison

The live benchmark interleaves three paired repeats for each of 20 synthetic repository settings. Both sides use Codex CLI 0.174.0, `gpt-6.2-sol`, the same task instructions and JSON plan schema, zero approved tools, and a 12,000-token per-turn budget. Standalone `codex exec` receives the allowlisted source in stable order. The harness routes a revision-scoped lexical packet through its durable model-job approval and Codex app-server. Both paths use private sandbox mounts and the same scoped HTTPS relay. Provider-supplied instructions can differ between CLI modes. The provider does not expose an immutable model revision in these receipts.

Correctness requires both identifying the actual Python default and returning the before and incremented values in the plan summary. The scorer checks source evidence with Python's AST. The benchmark covers context retrieval and grounded planning. Repository edits and tool-enabled coding success remain unmeasured. Provider counters report cached input as a subset of input. Latency includes egress startup, persistence where applicable and the provider round trip. Child CPU excludes the Python benchmark parent and cloud computation. Token reservations for attempts without a usage receipt are reported separately from measured usage.

| Metric across 60 pairs | Standalone Codex | Harness |
|---|---:|---:|
| Correct results | 26/60 (43.3%) | 47/60 (78.3%) |
| Input tokens | 469,873 | 366,403 |
| Cached input tokens | 78,720 | 89,600 |
| Output tokens | 4,656 | 4,140 |
| Mean measured tokens per attempted result | 7,909 | 6,176 |
| Measured tokens per correct result, including failure cost | 18,251 | 7,884 |
| End-to-end latency p50 / p95 | 7.323 s / 8.920 s | 7.299 s / 12.510 s |
| Settings incorrect in at least two repeats | 13/20 | 2/20 |
| Summed local child CPU | 0.517 s | 2.902 s |
| Sampled local process tree peak RSS | 206,872 KiB | 206,416 KiB |

Median paired savings were 22.11% for input and 22.01% for input plus output. A task-grouped bootstrap gave a 95% interval of 21.89–22.08% for total tokens. This sample met the 20% target with more correct results. Its slower harness p95 and 13 incorrect harness plans remain meaningful costs. The 120 measured turns took 928.749 seconds cumulatively. Samples at approximately 250 ms intervals started after the initial turns. The sampled scratch peak was 287,446,365 logical bytes and host free swap was unchanged. Three unscored standalone startup attempts carried 36,000 conservatively reserved tokens with unknown actual usage. [Trial receipts and resource sample](../benchmarks/evidence/stage1-codex-comparison.json)

Reproduce the aggregate offline with `python3 -m benchmarks.codex_comparison benchmarks/evidence/stage1-codex-comparison.json --summarize`. For a fresh live run, use `python3 -m benchmarks.codex_comparison .agent-harness/stage1-codex-new.json --binary "$CODEX_BINARY" --auth "$CODEX_AUTH_FILE"` from an initialized local workspace. Set those variables to the native executable and the owner's private official sign-in file. This sends synthetic data to Codex and uses the associated subscription. Reuse the output path to resume completed pairs.

## Remaining findings and scope limits

| Priority | Finding and impact |
|---|---|
| High for broader adoption | The release-ready profile is limited to pure offline Python. Hosted authentication, arbitrary runtimes, dependency installation and deployment assurance have no complete evidence profile and are blocked. A release report is scoped evidence, not production certification. |
| High for deployments with third-party dependencies | The harness inventories hashed PyPI entries and suggests versions reported fixed by OSV. It cannot automatically verify, install and functionally test substituted artifacts in the supported sandbox. |
| Medium | The DAG has ten narrow role contracts and durable project-scoped artifacts. Generic model-assisted roles with individually configurable providers, budgets and private memories are outside the current implementation. The two available model routes have distinct contracts and explicit selection. |
| Medium | Host disk protection, power-loss durability, independent penetration testing and certification were outside the observed tests. Project key revocation is local state. Recipients need an independent trusted public key and revocation channel for shared evidence. |
| Medium | The Git destination is checked for live worktrees before a ref CAS. Git does not combine that check with the ref update. A concurrent trusted operator can create a checkout between them. |
| Medium | The installed cloud transport and OAuth credentials rely on vendor behavior. Hybrid negotiation is enforced for the OSV advisory route. Application code cannot attest the TLS policy of every external provider. |
| Medium | Secret detection is pattern based. File restrictions, explicit egress approval and independent review remain important. Static source checks cannot prove the absence of exploitable behavior. |

Improve Stage 2 by pairing each template with explicit trust boundaries and tested runtime evidence, then expanding the signed profiles. Keep dependency acquisition separate from execution and bind packages by hash before applying advisory remediation. Add representative repository changes and independent security review before using benchmark improvements as production assurances.
