# Session checkpoint

Phase 0 was approved and established by commit `1b1f175`. Phase 1 is on `phase-1/offline-runtime`. The [README](../README.md) contains clean-profile commands and the acceptance test entry point.

- The coordinator uses a foreground asyncio server, a private Unix socket and one SQLite WAL writer per project. Registration pins the root identity. Linux `openat2` resolves a relative path beneath the pinned root and refuses symlinks and mount crossings.
- The only executable operation is a live file-size read inside the coordinator. The committed running transition serves as its execution intent. Startup can repeat the metadata read if interrupted. The database records one terminal result per operation key. A changed file may produce a different size on the repeated read.
- Phase 1 uses task versions and an OS lock for fencing. Worker leases and external-effect reconciliation belong to later slices. The host owner and state directory parents remain trusted. Support was exercised on Ubuntu x86-64 with Python 3.13.14 and SQLite 3.53.2.
- Four acceptance tests cover clean-profile setup, isolation, path and approval denials, cancellation, the resource gate and 240 SIGKILL trials across six transitions. Recovery preserved committed event prefixes and produced one terminal state per operation key. Run them with `python3 -m unittest discover -s tests -v`. Compilation passed. Static type checking and automated linting await an installed tool.
- The acceptance run measured 25,580 KiB peak coordinator RSS against 256 MiB for 1,000 completed tasks, 3.29 seconds elapsed, 2.79 seconds coordinator CPU and 4,455,976 bytes of SQLite files including live WAL and shared memory.
- Obtain approval before starting Phase 2. Its gate includes sandbox enforcement for repository subprocesses, dirty-tree preservation, stale-base rejection and secret scanning before local commits. Process SIGKILL tests in Phase 1 exercise transaction recovery. Power-loss durability and namespace/cgroup enforcement remain unverified.

## Phase 2

The CLI imports an existing local branch into broker-owned Git metadata, prepares a private worktree, and stages a replacement of one existing file. It validates a fresh read-only snapshot with Bubblewrap under a user systemd service. The kernel preflight checks the cgroup limits and a four-CPU scheduler affinity mask. A seccomp rule denies widening that mask. The coordinator records the exact tree and receipt. The user approves that tree before a Conventional Commit is written to the private task ref.

SQLite schema version 2 adds local changes and their events. Restart revokes an interrupted worker's launch permission and stops its service. Commit intent is recorded before advancing the private ref with an expected-old check. An interrupted prepare can be retried with its original operation key. Failed worktrees are retained.

Phase 2 handles existing local branches, regular files and a fixed Python validator. Source ref freshness is checked immediately before advancing the private ref. That check and the private ref update span two repositories. Source integration, repository subprocess output retention, durable storage quotas across accumulated worktrees, and power-loss tests remain outside this slice.

The Phase 2 acceptance run measured 6,602,752 bytes peak sandbox memory for a clean build and 23,785,472 bytes for the process-limit fixture, both within the 2 GiB cgroup cap. The latter consumed 0.319 seconds of worker CPU. The 1,000-task regression run measured 26,208 KiB coordinator peak RSS against 256 MiB, 3.48 seconds elapsed, 2.96 seconds coordinator CPU and 4,472,360 bytes in live SQLite files. Phase 3 requires owner approval.

The final `scripts/check` run passed Ruff lint and format checks, strict mypy for 11 sources, and all 12 acceptance tests in 167.932 seconds. This includes the 240 Phase 1 SIGKILL trials.
