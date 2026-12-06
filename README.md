# Agent Harness

A local-first engineering runtime for one developer working across independent repositories. The current release provides offline project registration, task approval, execution history and crash recovery.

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

## Design

Read the [requirements and provider evidence](docs/requirements.md), [runtime design](docs/architecture.md), [threat model](docs/threat-model.md) and [delivery gates](docs/roadmap.md). The [storage and scheduling decision](docs/adr/0001-local-execution.md) records migration triggers. [Engineering rules](AGENTS.md) apply to future work.

The [session checkpoint](docs/checkpoint.md) records the current implementation, measurements and next approval gate.

## Publishing milestones

Enable the checked-in hooks in a trusted clone with `git config --local core.hooksPath .githooks`. Configure your GitHub-provided noreply email with `git config --local user.email YOUR_NOREPLY_EMAIL`. The staged check reads committed candidates from the index. The pre-push check inspects branch histories for private paths, common credential patterns and public-safe commit email addresses. Review staged changes and validate each milestone before publishing. Pattern checks supplement manual review and can miss credentials.
