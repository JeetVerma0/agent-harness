# Scope and feasibility

## Host evidence, 2026-12-06

Initial Git status showed unborn main, zero tracked content and no remote. Ubuntu 26.04.1, i7-13700H, 14 cores / 20 threads, 30 GiB visible RAM, 8 GiB swap and 520 GiB available on the workspace volume. Integrated graphics are owner-reported. Git 2.53.0, gh 2.46.0, Python 3.13.14 and its SQLite 3.53.2 were present. bwrap is installed; effective namespace and cgroup delegation require an execution test.

| Probe | Evidence and limit |
|---|---|
| codex login status | CLI 0.174.0 reported ChatGPT login. App-server help exposes stdio and schema generation emitted initialize, start-turn, interrupt and resume contracts. A separate cloud turn, usage events, policy configuration and subscription throughput remain unverified. |
| gh auth status | Host keyring login succeeded with HTTPS and repo/workflow scopes. The network sandbox reported invalid credentials. Remote write authorization is repository-specific and untested. |
| Ollama loopback API | Sandboxed socket denied. Host tags listed both requested models. With num_gpu=0, synthetic generation returned text but missed an exact OK instruction at eight output tokens. Embedding returned 1,024 finite components, squared norm approximately 1. One probe establishes neither classification accuracy nor sustained speed. |

Codex owns sign-in and refresh. ChatGPT access does not establish an API-key budget or guaranteed concurrent service. Keep a capability matrix per installed version. Ollama exposes embedding shape and timing in its response. [Codex authentication](https://developers.openai.com/codex/auth/) · [App-server protocol](https://developers.openai.com/codex/app-server/) · [Ollama embeddings](https://docs.ollama.com/api/embed)

## Release contract

| Capability | MVP acceptance on disposable fixtures |
|---|---|
| Project setup | From a clean supported Ubuntu profile follow documented setup, create an unborn repo and import an existing dirty repo. A second project cannot retrieve either project's history. |
| Plan to change | Natural-language request yields reviewable requirements, plan DAG and acceptance checks. Rejecting plan dispatches zero mutation tasks. Approved single-file change reaches a reviewed local commit with passing evidence. |
| Execution | Two independent ready tasks can overlap within quotas. Cyclic plans rejected. Failed prerequisite blocks dependants. Kill, cancel and quota exhaustion preserve inspectable progress. |
| Intelligence | Per-role configuration, scoped memory and validated handoffs. Cloud unavailable pauses demanding work. Local retrieval and history stay usable offline. |
| Context and quality | Reproduce paired token and correctness evaluation in the roadmap. Unknown dynamic references remain explicit. Every integrated change references exact diff, tests, scan results and approval. |
| Operations | CLI shows task states, approvals, resource and usage ledger, resume and cancellation. Exposed secrets in synthetic fixtures block commit, push and cloud export. |

MVP ends at roadmap slice 4. Later releases add GitHub publication, encrypted portable backups, dashboard and multi-language coverage. Multi-user hosting, distributed workers, autonomous penetration testing and guaranteed provider availability are outside scope. Disk encryption and a trusted local user are deployment assumptions for confidential MVP projects. Local-first permits explicitly approved cloud disclosure. Durable progress means reconstructing committed inputs and effects; opaque model inference cannot be resumed at an arbitrary token.
