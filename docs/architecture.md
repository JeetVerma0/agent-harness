# Runtime design

The first supported topology has one trusted owner and one coordinator per active project. CLI commands submit typed requests over a user-private Unix socket. The coordinator owns scheduling and durable transitions. Closing a client leaves committed work recoverable. Domain code depends on storage, repository, provider and executor interfaces; adapters own SDK types, subprocesses and credentials.

```mermaid
flowchart LR
  CLI --> Coordinator
  Coordinator --> State[(Project SQLite)]
  Coordinator --> Context
  Context --> Index[(Project index)]
  Coordinator --> Policy
  Policy --> Provider[Provider broker]
  Policy --> Executor[Isolated command worker]
  Policy --> Git[Trusted Git broker]
  Provider --> Cloud[Codex app-server]
  Provider --> Local[Ollama loopback]
  Git --> Worktree
  Executor --> Worktree
```

## Agents and handoffs

A role is a versioned configuration instantiated for a task attempt. Store instructions, provider/model selector, allowed operations, project/role memory namespace, schemas and budgets separately for each role. The following are initial ceilings. Effective rights intersect role, task, owner policy and sandbox capability.

| Role | Input → accepted output | Capability |
|---|---|---|
| Master orchestrator | approved goal + states → ready IDs or escalation | deterministic scheduler, no shell |
| Requirements | request → constraints and acceptance cases | read approved context |
| Architecture | constraints + boundaries → decision proposal | read symbols and design |
| Planning | approved design → acyclic tasks and checks | propose dependencies |
| Backend | assigned server scope → patch and rationale | propose scoped edits |
| Frontend | assigned UI scope → patch and rationale | propose scoped edits |
| Testing | acceptance cases + candidate → test patch and observed run IDs | propose tests, request sandbox run |
| Review | immutable diff + evidence → findings and verdict | read, separate attempt |
| Security | permitted diff + policy → defensive findings and fixes | read-only static review |
| Documentation | approved behavior and evidence → documentation diff | propose scoped docs |

Instantiate only roles required by the approved plan. Each attempt loads its manifest and committed memory, receives one handoff, returns schema-checked artifacts, then releases resources. Memory entries carry origin revision, evidence span, author role and expiry. Revalidate stale claims; sharing requires a coordinator-mediated artifact reference.

Handoff envelope requires schema version, project, task, attempt, parent artifact digests, base revision, goal, allowed paths, checks, budget and deadline. Result contains status, artifact digests, evidence, usage and unresolved questions. Validate IDs, scope, schema and revision before accepting. Model-authored IDs cannot mint approvals. Supervisor validates role output and passes only required references to successors.

## Scheduling, persistence and recovery

Plan approval binds a DAG digest. Reject cycles and missing predecessors. Dispatch ready tasks in stable priority/creation order after reserving CPU, memory, provider and path-conflict slots. Serialize integration. Replan on overlapping changes or stale base.

Task states progress from proposed through approved, ready, running, validating, awaiting integration and completed. Rejection/cancellation terminates pending work. Dependency failure blocks descendants. Transient errors enter retry-wait with capped jitter and provider retry-after; two retries per task by default. Auth failure, quota expiry without a reset time, uncertain side effects and exhausted budgets pause for intervention. Persist deadline and retry count across restarts.

Project DB holds projects, plans, tasks, dependencies, attempts, leases, policy versions, approvals, memory, artifacts, effect intents, events and usage reservations. Store immutable large artifacts by content digest in a private directory; fsync and atomically publish before committing references. Garbage collect unreferenced blobs after a grace interval. Each transition checks expected version and lease generation, updates snapshot, and appends event and any effect intent in one transaction. Unique logical operation keys prevent duplicate dispatch records. External calls occur after commit.

On startup acquire lock, fence expired workers, kill surviving worker groups and reconcile intents against actual refs, artifacts or provider status. If a remote operation may have succeeded and cannot be queried, pause with evidence. Never promise exactly-once inference. Persist thread/turn IDs when issued. Resume only with matching policy, project and context scope; otherwise reconstruct from accepted artifacts. Cancel by fencing new effects, interrupting turn, terminating the worker cgroup after grace, recording partial results and reconciling any in-flight operation. A completed effect remains in history.

## Providers and context

Provider adapters expose capabilities, start, event stream, interrupt and optional resume/usage. Embedding is a separate batched interface. Route hashes, classification by fixed rules, scheduling and tests through deterministic tools first. Route bounded summaries, metadata and commit suggestions to local Qwen after validation; escalate ambiguous output only within approved cloud scope. Route design, difficult patches and review to Codex. Reserve estimated input plus maximum output per task/role before dispatch; charge actual usage when available, flag estimates and retain conservative reservations for ambiguous calls. No automatic paid fallback.

Prefer app-server stdio for structured turns, interruptions and approval requests. Generate protocol types against the installed CLI, test negotiation and reject unsupported permissions/events. The official SDK is a simpler candidate for sequential jobs; richer event and permission control justifies the app-server integration cost. Run the provider against a sanitized staging directory with only the approved packet, tools disabled or brokered, no inherited project configuration or plugins. Treat its patch as data. Confirm confinement end-to-end before enabling cloud work. [App-server](https://developers.openai.com/codex/app-server/) · [Codex SDK](https://developers.openai.com/codex/sdk/)

Index each approved repository snapshot plus explicit dirty overlay by path and content hash. Walk allowlisted regular files, skipping generated, binary, ignored and sensitive paths. Diff manifests after startup and filesystem events; remove deleted edges/chunks and update affected importers atomically by index generation. Start with Python AST for definitions/imports and lexical search for other languages. Evaluate pinned Tree-sitter grammars per language for syntax spans and incremental parsing. Resolved, heuristic and unknown references retain distinct confidence. Derive candidate test links from imports, naming and observed runs; annotate declared architecture boundaries. Track task dependencies separately from code edges.

Queries include symbol definition, callers, module neighbors, related tests, changed spans and top relevant chunks, all bound to project, revision and source locations. Assemble from task goal, changed symbols, lexical hits and bounded graph traversal; merge optional semantic hits using reciprocal rank fusion. Index code, approved documents and memories separately. Chunk by symbol, cap by bytes/tokens. Store embeddings keyed by source digest, model digest and chunker version. Bound exact cosine scans by candidate set and benchmark recall. Deduplicate overlapping spans, pack by relevance and remaining budget, preserving signatures, changed lines and provenance. Compress lower-ranked text locally; retrieve originals for decisions. Cache by project, revision/overlay, role, policy, model and query version. Recheck disclosure policy on cache reads. Track provider prompt-cache usage only if reported.

## Git and interfaces

Create projects in an owner-selected empty destination or register existing repositories by canonical identity. For unborn repositories request explicit initial content before establishing a base commit. Snapshot dirty state as read-only context with owner consent; never stash or overwrite it implicitly. Git broker creates a task branch and worktree from the approved SHA. Workers see a scoped copy without writable Git metadata. Broker checks patch paths, expected blobs, modes and size, stages intended hunks only, scans staged objects, runs project checks in isolation and records exact tree, commands and exits. Skip empty commits. Approval binds tree, base, checks and destination; revalidate after rebase/conflict or target movement. Integrate with expected-old ref checks and refuse unsafe updates to checked-out dirty branches. Roll back integrated work via reviewed revert. Retain failed worktrees until owner-authorized cleanup.

The GitHub broker uses official GitHub CLI authentication, validates the destination repository, and scans outgoing objects. Approved publication creates a checkpoint branch and draft PR. Recovery correlates branch, commit and recorded remote IDs. CI receipts bind to the exact head SHA, and the broker checks base-branch protection. An encrypted project backup preserves execution state separately from the checkpoint branch.

Use standard Python types and explicit validation at versioned boundaries. The authenticated loopback dashboard uses the same coordinator commands as the CLI, with vanilla JavaScript and no framework dependencies. Adopt MCP only for a named integration with an assessed trust boundary. Exclude host daemon sockets from workers if reproducible container builds are added. Record structured local events before adopting opt-in telemetry export.


## Stage 1 dashboard and release evidence

The loopback dashboard delegates approved workflow actions to the same coordinator contract as the CLI. Pagination keeps graph responses bounded, and the overview reads only summary usage and state. Backup key custody and remote publication are handled through explicit local commands.

The release assessor separately checks the integrated commit and its protected validation evidence. An unsupported build or security capability blocks readiness. For the supported offline Python profile the coordinator signs the canonical report containing the exact tree, SBOM and findings. External GitHub checkpoint publishing remains a draft-review workflow. [Security policy](security-policy.md) · [Engineering audit](stage1-audit.md)

## Reviewed model edits

Phase 7 extends the existing model receipt with a role and a token budget. Project defaults and role overrides select the existing Codex or Ollama route. Named, owner-managed memory lives in the same project database under a role key. Selecting a memory entry is explicit and the selected text is part of the reviewed model packet.

Engineering proposals bind the source branch, index revision, overlay and retrieved paths to the model request. The model returns exact old/new text fragments. Once the result is accepted, a deterministic compiler resolves the approved base blobs and creates the existing task contracts. The compiler cannot grant additional file access, modify the base validator, run a workflow or apply a commit. Those actions remain under their existing approval and validation transitions.

Each proposal records its execution mode, selection policy, retrieval policy and ceilings. Automatic allocation uses deterministic scope and risk signals. Optional Qwen advice is isolated in its own approved local job and can raise Fast to Standard. The structured Codex turn supplies scoped edits. One approved escalation can reuse a workflow budget after subtracting charged or reserved attempts. Idle roles make no provider calls. Fast sources can be read from committed blobs without writing an index. Full indexing uses the existing incremental graph.

Full mode accepts explicitly scoped new paths against an absent base blob. Interdependent changes use one combined-tree validator because validating each intermediate tree would reject valid cross-file changes. Their workflow evidence records deferred execution testing, and integration still requires the actual passing sandbox receipt. The bootstrap validator remains owner-side Git content, and the model has no permission to replace it.

Phase 8 uses the existing local change state machine for a single locked dependency repair. Project-scoped wheel intake and version checks run before the worker. The verified bytes are copied into a private read-only validation snapshot. The normal cgroup, network and process controls apply. The receipt binds the artifact digest to the candidate tree and expires for pending approval and commit. Release policy 2 signs the canonical report and its validation receipt digest for supported profiles.

The guided workspace composes the existing model, DAG and integration states under one request identifier. It derives the resumable stage from their durable rows. The browser carries the current digest and version after the owner reviews the exact outbound packet, plan or validated diff. Creation of a separate local destination branch uses an expected-absent reference update. Neither model configuration nor dashboard convenience changes sandbox or egress authority. [Stabilization report](stabilization.md)
