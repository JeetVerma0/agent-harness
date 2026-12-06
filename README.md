# Agent Harness

A local-first engineering runtime for one developer working across independent repositories. The current release provides offline task recovery and local Git changes with sandboxed validation and explicit approval.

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


## Design

Read the [requirements and provider evidence](docs/requirements.md), [runtime design](docs/architecture.md), [threat model](docs/threat-model.md) and [delivery gates](docs/roadmap.md). The [storage and scheduling decision](docs/adr/0001-local-execution.md) records migration triggers. [Engineering rules](AGENTS.md) apply to future work.

The [session checkpoint](docs/checkpoint.md) records the current implementation, measurements and next approval gate.

## Publishing milestones

Enable the checked-in hooks in a trusted clone with `git config --local core.hooksPath .githooks`. Configure your GitHub-provided noreply email with `git config --local user.email YOUR_NOREPLY_EMAIL`. The staged check reads committed candidates from the index. The pre-push check inspects branch histories for private paths, common credential patterns and public-safe commit email addresses. Review staged changes and validate each milestone before publishing. Pattern checks supplement manual review and can miss credentials.
