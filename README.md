# Agent Harness

A local-first engineering runtime for one developer working across independent repositories. It provides durable workflows, sandboxed Git changes, revision-scoped retrieval, approved Codex and Ollama tasks, encrypted backups, and signed release checks for supported applications.

## Run the offline slice

Use Linux x86-64 or arm64 with Python 3.11 or later, SQLite WAL support and kernel support for `openat2`. From the repository root, run the module directly. Its runtime uses the Python standard library and the Linux system interface.

```bash
python3 -m agent_harness doctor
project_root=$(mktemp -d)
printf 'fixture\n' > "$project_root/example.txt"
python3 -m agent_harness --project demo register "$project_root"
python3 -m agent_harness --project demo serve
```

In a second terminal at the repository root:

```bash
python3 -m agent_harness --project demo submit example example.txt
python3 -m agent_harness --project demo show example
python3 -m agent_harness --project demo approve example 1
python3 -m agent_harness --project demo run example
python3 -m agent_harness --project demo events
```

Review the path and version from `show` before approving. The operation returns the live size of a regular file in bytes, with approval scoped to the project, operation key, path and version. Approval expires after ten minutes. To renew an expired approval, use the latest task version. To cancel a pending or approved task, use `cancel example VERSION`. Event pages contain up to 100 entries. Pass the last `seq` as `events --after SEQ` to continue.

Use Ctrl-C to stop the coordinator. Start `serve` again to recover an interrupted read whose running event committed. If no running event committed, issue `run` again while the approval is current. A repeated `submit` with the same key and path returns the existing task. Choose a new project name for a new workspace and a new key for a new operation.

The default state location is `~/.agent-harness`. Pass `--state /private/path` before the command to use a separate profile. Pick a location outside registered project directories, with trusted parent directories and a path short enough for Unix sockets. Run acceptance tests with `python3 -m unittest discover -s tests -v`.

## Validate and commit a local change

Use the Linux setup above with Git, Bubblewrap and a running user systemd manager. The source must be a local repository with its own Git directory, an existing branch and a tracked `validate.py`. The validator is part of the base revision. It runs using the system Python standard library against a fresh read-only snapshot. It can write build artifacts under `/tmp`.

Register the source and start its coordinator:

```bash
python3 -m agent_harness --project local-change register /path/to/project
python3 -m agent_harness --project local-change serve
```

In a second terminal, prepare a replacement of one existing file. This example uses `src/config.py` and a replacement file outside the source repository.

```bash
python3 -m agent_harness --project local-change change-prepare tune main src/config.py \
  "$(git -C /path/to/project rev-parse main:src/config.py)" /path/to/replacement.py
python3 -m agent_harness --project local-change change-diff tune
python3 -m agent_harness --project local-change change-validate tune
```

Review the validation result and diff before approving. Use the returned version and tree in `change-approve tune VERSION TREE`, then use the new version in `change-commit tune VERSION 'fix: adjust runtime configuration'`. Each command takes the same `python3 -m agent_harness --project local-change` prefix. The commit lands on the private task branch under the project's state directory. The source branch and its working files are untouched. Use `change-show`, `change-events` and `change-cancel tune VERSION` to inspect or cancel work.

Run the development gates from the repository root after installing the [pinned tools](requirements-dev.txt) into a virtual environment. With the environment active, run `scripts/check`. Phase 2 acceptance requires the actual Linux sandbox. A missing user manager or unavailable kernel control prevents validation.


## Run an approved model task

A model receives the UTF-8 packet you supply, up to 2,048 bytes. Review the exact packet before approving its digest. The coordinator never assembles repository files into a packet in this slice.

For a local extractive incident summary, start a coordinator normally with the two documented Ollama models already available on loopback. For cloud planning, pass `--codex-bin PATH` with the native Codex CLI **0.174.0** executable and `--codex-auth-file PATH` with its private, official file-backed sign-in. The harness mounts only that credential file read-only into the provider. Complete sign-in renewal through Codex if the provider reports an authentication failure.

```bash
python3 -m agent_harness --project demo model-submit request ollama /path/to/packet.txt
python3 -m agent_harness --project demo model-show request
python3 -m agent_harness --project demo model-approve request VERSION PACKET_DIGEST
python3 -m agent_harness --project demo model-run request NEW_VERSION
```

Use the `codex` route for a compact plan. Review its result and supply its version and artifact digest to `model-accept request VERSION RESULT_DIGEST`. Approving a packet authorizes the selected model call. Accepting a plan stores the decision without executing the plan.

Use `model-cancel request VERSION` from another terminal to interrupt an active cloud turn. Paused requests require a new approval before retry. The ledger retains reservations when provider usage is unknown, including after a process interruption, and caps each request at two attempts.


## Build and integrate an approved workflow

Use `index-refresh BRANCH` to capture tracked supported files from the current checkout. The index reports the Git revision and dirty overlay digest. `index-query graph QUERY` returns bounded source spans. Use `index-embed` to populate the local embedding cache in batches and `index-query hybrid QUERY` to use cached vectors in ranking. No index operation sends files to a cloud provider.

### Start from a natural-language request

Use an existing committed repository with a tracked `validate.py` and start a coordinator configured for Codex as described above. Refresh the index of the checked-out base. Run `engineering-propose plan main 'Describe the change and name the relevant source symbol'`. This prepares a bounded request with retrieved excerpts. Inspect its packet and digest before calling `model-approve plan VERSION DIGEST` and `model-run plan NEW_VERSION`.

Review the returned summary and exact edits. Use `model-accept plan VERSION RESULT_DIGEST` and then `engineering-draft work plan`. The compiler resolves the original blobs and creates patch, testing, review and security nodes. It rejects unsupported output, changed snapshots and edits outside the reviewed packet. It supports small replacements to existing indexed files. The owner supplies neither patch files nor a DAG manifest in this flow. Review the drafted workflow, approve its digest, run it, and follow the integration commands below. A failed validation blocks the commit.

### Configure roles and memory

Use `role-configure project codex 24000` for a project default and `role-configure planning codex 12000` for an override. The budgets cover one or two reservations per request, at 12,000 tokens for Codex and 5,000 for Ollama. Provider receipts settle actual usage. Missing receipts retain the reservation. A budget is a local admission and acceptance limit.

Use `model-role-submit ID ROLE PACKET_FILE` to select the effective route for a named role. Add `--memory NOTE` to include an entry explicitly in the packet. Set or inspect notes with `role-memory-set ROLE NOTE TEXT` and `role-memory-show ROLE NOTE`. An empty value deletes a note. Notes are local to the project and role, with no automatic sharing. Review any selected note before approving cloud disclosure. The engineering workflow requires Codex's structured output. The Ollama route remains available for local summaries.

### Submit or integrate a workflow

Run `workflow-roles` for the role input and output contracts. Submit a JSON manifest with `workflow-submit ID FILE`. Each node names its role, predecessor IDs, and role-specific input. `plan` can reference an accepted cloud plan from this project or be `null` for an owner-authored workflow.

```json
{
  "branch": "main",
  "plan": null,
  "nodes": [
    {
      "id": "requirements",
      "role": "requirements",
      "dependencies": [],
      "input": {"checks": ["Retention is nine days."]}
    },
    {
      "id": "design",
      "role": "architecture",
      "dependencies": ["requirements"],
      "input": {"path": "settings.py"}
    }
  ]
}
```

Approve using `workflow-approve ID VERSION DIGEST`, then run `workflow-run ID NEW_VERSION`. The scheduler runs at most two independent nodes together, serializes same-path work and sandbox tests, and blocks descendants of failed nodes. `workflow-pause ID VERSION` lets the current batch settle before pausing. Reapprove a paused workflow before resuming.

A patch node supplies the path, expected Git blob ID and replacement. To integrate it, add `testing`, `review`, and `security` nodes that directly depend on that patch and set their input `target` to its node ID. Create a local destination branch at the indexed base and leave it unchecked out. For a completed workflow:

1. Use `integrate-propose ID WORKFLOW_ID DESTINATION_BRANCH`.
2. Run `integrate-validate ID` to prove the combined tree passes the base-owned validator.
3. Review the evidence, then use `integrate-approve ID VERSION DIGEST`.
4. Run `integrate-apply ID NEW_VERSION 'fix: update retention policy'` to advance the destination branch with a compare-and-swap check.

Run these commands with the same project CLI prefix. Integration leaves the checked-out branch and files alone. An interrupted ref update is reconciled by comparing the recorded commit to the actual destination ref.


## Publish an approved checkpoint

Start the coordinator with `serve --github OWNER/REPO` to authorize that GitHub repository as the destination. Authenticate through `gh auth login`. The base branch must already be protected and match the validated integration parent.

1. Use `remote-propose ID INTEGRATION_ID BASE TITLE CHECK_NAME [CHECK_NAME ...]` to select a validated local integration and required check names.
2. Inspect the scope with `remote-show ID`, then approve the version and digest with `remote-approve ID VERSION DIGEST`.
3. Use `remote-publish ID NEW_VERSION` to create the checkpoint branch and open a draft pull request.
4. Use `remote-ci ID` to import fresh checks for its exact head. Use `remote-issue NUMBER` to sync issue status and title.

After an ambiguous response use `remote-reconcile ID`. The broker adopts a matching draft and avoids a second create request when an earlier request may have succeeded. It checks the destination's identity and visibility, scans outgoing history, and never overwrites an existing checkpoint ref. It leaves merging to GitHub's review and protection rules.

## Export and restore a project

Run `crypto-keygen FRESH_KEY_DIRECTORY` to generate a private ML-KEM-768 recipient key and an ML-DSA-65 issuer in an owner-private directory. Pin the reported certificate fingerprint through a trusted channel. Use `backup-create OUTPUT.cms RECIPIENT.pem` with the project coordinator running. The default CMS suite wraps the backup key with ML-KEM-768 and protects the contents using AES-256-GCM. Use a trusted OpenSSL 3.6 or newer for this profile. Set `AGENT_HARNESS_OPENSSL` to an absolute executable path if the system default is older. Keep the archive and keys outside tracked source.

On the destination host, use `python3 -m agent_harness --state PATH --project NAME backup-restore INPUT.cms PRIVATE_KEY FRESH_SOURCE_PATH`. The state project and source paths must be new. The restore authenticates the archive before reading its members and verifies their digests before reconstructing state. Use archives from a trusted source. Recipient encryption authenticates content integrity but does not identify the sender.

The archive excludes untracked files, dirty source overlays, repository indexes, credentials and Codex rollout files. Explicitly approved task packets and change artifacts are included. Rebuild the index and renew mutation approvals after restoring. To rotate the recipient key, restore into a fresh profile, export against the new certificate, and verify a second restore before retiring the old key. Store recovery material separately. An existing archive still needs the key for its original certificate.


## Local dashboard and release policy

With a project coordinator running, run `python3 -m agent_harness dashboard --launch-file ~/.agent-harness/dashboard.link` and open the one-time URL stored in the private state file. The dashboard binds to IPv4 loopback. It displays workflows, approvals, roles, activity, recent release findings, Git history, per-role model usage and paginated graph edges. Activity and usage refresh while the page is visible. Security results describe the revision assessed. Workflow commands use the same authorization checks as the CLI.

Use `release-check INTEGRATION_ID --signing-key PATH/issuer.key` to assess a validated local integration. A report contains the exact commit and tree, security findings, a CycloneDX SBOM and, when all gates pass, an ML-DSA-65 attestation. The supported release profile is pure offline Python. Networked applications, password handling, unverified package installations and unsupported language profiles stay blocked until their evidence can be assessed. See the [default security policy](docs/security-policy.md) for migration, audit scope and external integration limits.


## Design

Read the [requirements and provider evidence](docs/requirements.md), [runtime design](docs/architecture.md), [threat model](docs/threat-model.md) and [delivery gates](docs/roadmap.md). The [storage and scheduling decision](docs/adr/0001-local-execution.md) records migration triggers. [Engineering rules](AGENTS.md) apply to future work.

The [Stage 1 engineering audit](docs/stage1-audit.md) records benchmark methods, security evidence and outstanding limitations. The [session checkpoint](docs/checkpoint.md) records milestone validation and recovery steps.

## Publishing milestones

Enable the checked-in hooks in a trusted clone with `git config --local core.hooksPath .githooks`. Configure your GitHub-provided noreply email with `git config --local user.email YOUR_NOREPLY_EMAIL`. The staged check reads committed candidates from the index. The pre-push check inspects branch histories for private paths, common credential patterns and public-safe commit email addresses. Review staged changes and validate each milestone before publishing. Pattern checks supplement manual review and can miss credentials.
