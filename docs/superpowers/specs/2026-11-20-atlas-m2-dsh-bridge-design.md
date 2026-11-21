# ATLAS Engineering Command Center — M2: Live Execution, Streaming, Git Diffs, Two Workers

**Status:** revised design, awaiting user review
**Date:** 2026-11-20
**Supersedes:** M2 architecture proposal of 2026-11-20 (Approach B approved)
**Scope:** Milestone 2 only. M3, M4 and M5 are explicitly out of scope.

---

## 1. Purpose and scope

M1 delivered a durable engineering task graph on VM 1 (`atlas-eng`, port 8110,
`/data/eng/eng.db`, own bearer token, per-session immutable event log and SSE replay).
M2 makes tasks actually execute on VM 2 through the existing DSH bridge, with:

- A — a real Git worktree per worker, private and isolated;
- B — a DSH job engine with exactly two concurrent execution slots;
- C — real-time stdout/stderr streaming into the M1 event store;
- D — live Git diff monitoring per worker and per session;
- E — lifecycle and restart recovery that never re-runs work and never reports false success;
- F — durable artifacts for everything a worker produced;
- G — factual observability events only.

Non-goals for M2:

- No review/approval workflow UI or endpoints (M3). M2 only guarantees that execution
  completion is **not** task acceptance.
- No merge/push of worker branches, no PR creation (M4).
- No multi-repo sessions, no remote Git hosting integration.
- No changes to the personal-assistant service, `pa.db`, Cloudflare worker, or Hermes chat routes.
- No new network ports and no sandbox weakening.

---

## 2. Corrections incorporated (from user review)

| # | Correction | Resolution in this design |
|---|---|---|
| 1 | Git metadata and worktree must be reachable inside the DSH sandbox; `.git` must resolve; status/diff/checkout/commit must work; workers must not read each other's Git metadata. | §6.1: each worker gets a **private shallow bare repo plus a genuine linked worktree**, both inside the one directory bound into its sandbox. The `gitdir:` path is identical inside and outside the sandbox, so `.git` resolves. Separate object stores; no shared writable Git data. Verified by sandbox integration tests (§10). |
| 2 | DSH execution status must stay separate from task acceptance; exit 0 must not mark code reviewed/accepted. | §6.5: new `review_state` on tasks. A successful process exit sets `review_state='pending'`, releases the lease, and leaves the task `running` (non-terminal) with dependents blocked. Only M3 may transition it to `done`. |
| 3 | Clarify slot sharing with legacy Hermes jobs; define scheduling, fairness, failure isolation; do not overclaim two-worker concurrency. | §6.2: a **single global FIFO queue of two slots shared by legacy and engineering jobs**. Engineering concurrency is 0–2, never guaranteed. No preemption; per-job isolation; slot accounting is rebuilt from systemd state, not memory. |
| 4 | Workspaces retained, but backup excludes worktrees — define recovery; never claim a workspace exists when it does not. | §6.9: terminal snapshots (binary patch, untracked archive, manifest) are written per workspace and copied to VM 1 as artifacts; VM 2 backup includes snapshots and job metadata, not worktrees. Startup and backup reconciliation mark missing workspaces `missing`; recovery is explicit, never automatic. |
| 5 | Test branch-based and exact-commit-based creation, in-sandbox Git ops, commits, patches, missing/advanced branch; no shared writable object storage. | §6.1.3 failure modes and §10 tests T2–T9. Each clone is independent; `origin` is removed after creation; force-push/advanced/missing branch behaviour is defined and fail-closed. |
| — | Keep M1 event schema and SSE transport. | §6.7: no schema change to `events`; new event types reuse the same table and `/events/stream`. |
| — | Preserve legacy Hermes DSH routes. | §6.2.7: `/tasks*` contracts unchanged; legacy jobs are `kind='legacy'` in the same queue. |
| — | No new network ports; do not weaken the sandbox; VM 2 first, VM 1 second. | §6.2.6, §6.8, §11. |

---

## 3. Current state (verified)

### 3.1 VM 1 — `assistant/eng_service/app.py` (M1)

- FastAPI + SQLite WAL at `/data/eng/eng.db`; token at `/data/eng/token`; bearer auth on all
  endpoints except `/health`; only `127.0.0.1:8110` (laptop-only firewall rule).
- Tables: `sessions`, `tasks`, `task_deps`, `agents`, `approvals`, `events`. No artifact table,
  no workspace/execution concept.
- `tasks.state` CHECK: `pending, ready, claimed, running, done, failed, cancelled, interrupted`.
- `tx()` = process lock + `BEGIN IMMEDIATE`; `add_event()` allocates `MAX(seq)+1` per session,
  scrubs secrets, truncates payloads over 4 000 chars; `interrupt_inflight()` at startup marks
  every `claimed`/`running` task `interrupted` and every live agent `stopped`.
- `_requeue_expired()` only considers rows with a non-null `claim_expires_at`.
- Tests in `assistant/eng_service/test_app.py` import `app as eng` and call
  `eng.claim_task`, `eng.tx`, `eng.scrub`, `eng.interrupt_inflight`, `eng.event_lines`.
  Any module split must re-export these names from `app.py`.

### 3.2 VM 2 — bridge, `dsh-ctl`, sandbox

- `bridge/app.py`: unprivileged `dsh-bridge`; only privilege `sudo -n /usr/local/sbin/dsh-ctl`;
  SQLite `/data/dsh/bridge/tasks.db`; token; existing API `/tasks`, `/tasks/{id}`, `/result`,
  `/files`, `/files/{rel}`, `/cancel`, `/health`; one `worker()` thread; `run_task()` uses
  `Popen(... "run" ...)` + `communicate()` (no streaming); states
  `queued/running/completed/failed/cancelled/timed_out/interrupted`; idempotency column
  `idempotency_key UNIQUE`; rate limit 60/min.
- `dsh-ctl`: `prepare` (inbox files, `git init`), `run` (`systemd-run --wait --pipe`, transient
  unit `dsh-<task>`), `stop`, `list`, `read`, `diff`. Sandbox: `User=dsh-runner`,
  `NoNewPrivileges`, `PrivateTmp`, `ProtectHome`, `ProtectSystem=strict`,
  `TemporaryFileSystem=/data`, `BindPaths` of only the task workspace + home,
  `MemoryMax=2G`, `CPUQuota=300%`, `RuntimeMaxSec`.
- `nftables`: ports 8000/11434 restricted to VM 1/localhost; `dsh-runner` cannot reach Tailscale;
  freellmapi 3001 forwarded only to VM 1/laptop.
- `vm2-backup.sh`: backs up bridge DB, freellmapi DB/key, `/etc/dsh`, sudoers, nftables,
  docker/ollama units, `dsh-ctl`, bridge `app.py`/token, freellmapi env; **no workspaces**.
- Model config: freellmapi `auto:smart` primary, Ollama `qwen3.5-4b-64k` fallback,
  `NUM_PARALLEL=1`, `MAX_LOADED_MODELS=1` — DSH jobs must therefore remain at **two** slots,
  not more.

### 3.3 Known gaps this milestone closes

- No way to execute an engineering task end-to-end from VM 1.
- Bridge runs one job at a time and buffers output until exit.
- No workspace ownership, branch discipline, diff attribution, cancel proof, or recovery.
- No artifacts table despite M2 spec's reference to an “M1 artifact table” — M2 creates it.

---

## 4. Architecture overview

```
Laptop client
   │  HTTPS/SSE (existing)
   ▼
VM 1  atlas-eng :8110  ── bearer ──►  VM 2  dsh-bridge :8000  ── sudo dsh-ctl ──► systemd transient units
   │  /data/eng/eng.db                  │  /data/dsh/bridge/tasks.db                 │  dsh-runner sandbox
   │  artifacts/                       │  /data/dsh/{inbox,jobs,workspaces,snapshots}
   └── SQLite source of truth          └── execution source of truth              └── real processes
```

- **VM 1 remains the task/acceptance source of truth.** It owns sessions, tasks, review state,
  artifacts metadata and the event log consumed by clients.
- **VM 2 remains the execution source of truth.** It owns jobs, workspaces, process state,
  log files and snapshots. VM 1 never assumes a job is alive: it asks.
- **Transport:** VM 1 polls the bridge over the existing authenticated connection. Client-facing
  streaming stays the M1 SSE endpoint. No new ports, no new public surface.

---

## 5. Data ownership and lifecycle summary

| Entity | Owner | Durable store | Retention |
|---|---|---|---|
| Session / task graph / events | VM 1 | `eng.db` | permanent |
| Execution attempt | VM 1 | `executions` table | permanent |
| Artifacts (patch, untracked, manifest, logs) | VM 1 copy + VM 2 snapshot | `eng.db` + `/data/eng/artifacts/` + VM 2 `/data/dsh/snapshots/` | VM 1 permanent; VM 2 7 days |
| Job record | VM 2 | `tasks.db` | permanent |
| Job logs | VM 2 | `/data/dsh/jobs/<job>/stdout.log`, `stderr.log` | 7 days after terminal |
| Workspace (repo + worktree) | VM 2 | `/data/dsh/workspaces/<job>/` | retained ≤ 7 days, then `cleanup_pending` → `cleaned` |
| Workspace snapshot | VM 2 + VM 1 | `/data/dsh/snapshots/<job>/` + artifacts | VM 1 permanent |

---

## 6. Detailed design

### 6.1 Workspace manager (Approach B)

#### 6.1.1 Layout

One directory per job, owned by `dsh-runner`, mode `0700`:

```
/data/dsh/workspaces/<job>/
  repo.git/            # private shallow BARE repo, created for this job only
  tree/                # genuine linked worktree checked out here
  workspace.json       # creation result: repo_key, base_branch, base_commit_resolved,
                       # branch, state, timestamps, error
```

- `tree/.git` is a **file** containing `gitdir: /data/dsh/workspaces/<job>/repo.git/worktrees/tree`.
- The sandbox (`dsh-ctl run`) binds the whole `/data/dsh/workspaces/<job>` at the **same absolute
  path**, so the `gitdir:` target resolves inside the sandbox exactly as outside.
- Each job clones independently. No two jobs share a `.git` directory, object store, ref store,
  index, or worktree. The source repository is read-only input.
- `repo.git` has `gc.auto=0`, no remote after creation, `core.bare=true`.
- The worktree has local identity: `user.name=ATLAS worker`, `user.email=atlas-worker@atlas.local`,
  `commit.gpgsign=false`, `advice.detachedHead=false`.

#### 6.1.2 Creation strategies

Input (written to `/data/dsh/inbox/<job>/workspace.json` by the bridge, validated by `dsh-ctl`):

```json
{"repo_key":"demo","repo_url":"/srv/atlas/repos/demo.git","base_branch":"main",
 "base_commit":null,"branch":"atlas/<session>/<worker>","max_depth":400}
```

- `repo_key` must appear in the bridge allowlist `/etc/dsh/bridge/repos.json`; the bridge never
  passes arbitrary paths or URLs through.
- Branch strategy (no `base_commit`):
  `git clone --bare --depth 1 --branch <base_branch> <repo_url> repo.git`, then record
  `merge-base`/tip SHA as `base_commit_resolved`.
- Exact-commit strategy (`base_commit` given):
  1. `git init --bare repo.git`;
  2. `git fetch --depth 1 origin <sha>` (works when the server permits reachable-SHA fetch);
  3. otherwise `git fetch --depth 1 origin <base_branch>`, require
     `git merge-base --is-ancestor <sha> FETCH_HEAD`;
  4. if it is an ancestor but absent, deepen (`--deepen` 50, doubling) up to `max_depth`;
  5. any other outcome → fail closed (see §6.1.3). No full-history fallback.
- Both strategies end with: `git remote remove origin`; `git --git-dir repo.git worktree add
  --detach tree <base_commit_resolved>`; `git -C tree switch -c <branch>`;
  write `workspace.json`; `chown -R dsh-runner:dsh-runner`; verify §6.1.4.
- All Git commands run as `dsh-runner` (`runuser`) so file ownership is correct before the
  sandbox ever starts, with `-c safe.directory=<workspace>` on each invocation (no global
  Git config is written for `dsh-runner`).

#### 6.1.3 Failure modes (fail closed)

| Condition | Result |
|---|---|
| `repo_key` not allowlisted / repo unreadable | `workspace_create_failed`, error `repo_unavailable`, job `failed`, no sandbox start |
| `base_branch` missing | `base_branch_missing`, job `failed` |
| `base_commit` not fetchable and not an ancestor within `max_depth` | `base_commit_unreachable`, job `failed` |
| Branch advanced after session pinned a SHA | Pinned SHA is used; the resolved SHA is recorded and displayed; no silent rebase onto the new tip |
| Branch force-pushed so pinned SHA vanished | `base_commit_missing` unless fetched by SHA; never fall back to the new tip |
| Disk full / git error | `workspace_create_failed`; partial directory removed |
| Existing directory for a reused job id | Refuse (`workspace_collision`); never reuse |

A workspace that fails creation is never marked `ready`, and the job never starts.

#### 6.1.4 In-sandbox verification

Before the worker starts, `dsh-ctl` runs a smoke check **inside the sandbox** (short-lived
`systemd-run` unit with the same properties as `run`):

1. `git rev-parse --git-dir` succeeds and points inside the workspace;
2. `git status --porcelain=v2` exits 0;
3. `git branch --show-current` equals the intended branch;
4. `git rev-parse HEAD` equals `base_commit_resolved`;
5. a scratch commit is created and `git log -1` shows it; then the branch is reset to
   `base_commit_resolved` so the worker starts clean.

Failure of any check → workspace `failed`, job `failed`, no worker process.

#### 6.1.5 States and transitions

`creating → ready → active → (completed | failed | cancelled) → retained → cleanup_pending → cleaned`

plus `missing` (reconciled, directory absent) and `unrecoverable` (recovery attempted, source
unavailable). Metadata is only ever written after the corresponding filesystem fact. A workspace
is reported as available only if a live `workspace-verify` passes.

#### 6.1.6 Retention, cleanup and safety

- Retained by default for 7 days after terminal, configurable (`WORKSPACE_RETENTION_DAYS`).
- Cleanup runs only when: job is terminal, snapshot files exist and verify (`sha256`), and the
  workspace state is `retained` (not `missing`).
- Cleanup deletes only the exact resolved path under `/data/dsh/workspaces/<job>` after a
  `realpath` check and a final `workspace-verify`; deletes via `git worktree remove --force`
  followed by removing `repo.git`, never a wildcard.
- The main branch and source repository are never checked out or written; there is no push
  capability (no remote).

#### 6.1.7 Snapshots (recovery source)

At every terminal transition (including failure, timeout, cancel and interrupt), `dsh-ctl
snapshot <job>` runs as `dsh-runner` with an **isolated temporary index**, so the worktree is
not modified:

1. `changes.diff` — `read-tree HEAD`, `add -A`, `diff --cached --binary HEAD` into
   `/data/dsh/snapshots/<job>/changes.diff`;
2. `untracked.tar` — files listed as untracked, tarred with normalized paths and size limits
   (≤ 200 MB total, ≤ 2 000 files);
3. `manifest.json` — repo_key, repo_url, base_branch, base_commit_requested,
   base_commit_resolved, branch, HEAD, `git status --porcelain=v2` digest, file counts,
   sha256 of the two files, snapshot time.

Snapshots are written as `dsh-runner` and then `chown`ed to `dsh-bridge` with mode `0640`
before the bridge is told they exist, so the unprivileged bridge can serve them. If
snapshotting fails, the job is still terminal but the execution records
`snapshot_error`; artifacts are then missing and the workspace stays `retained` (never cleaned)
until an operator resolves it.

### 6.2 Bridge job engine

#### 6.2.1 Two slots, shared with legacy jobs

- **Global concurrency limit: 2**, shared by all jobs (`kind` = `legacy` or `engineering`).
  The limit lives in one scheduler, not in per-kind counters.
- **Scheduling:** strict FIFO by `created_at`, tie-break `task_id`, **across both kinds**.
  No preemption; no priority that starves legacy jobs. The legacy worker may only take the
  globally oldest queued job; if that job is engineering, it waits for the scheduler instead of
  skipping ahead.
- **Engineering concurrency is not guaranteed.** It is between 0 and 2 depending on legacy
  load. At most 2 engineering jobs can ever run, because the global cap is 2.
- **Fairness:** because the queue is globally FIFO, a long legacy backlog delays engineering
  jobs equally with later legacy jobs. The plan exposes `queue_position` and
  `running_by_kind` via `/health` and `/jobs/{id}` so the limitation is visible, not hidden.
- **One slot authority:** the scheduler is the only component that promotes a job into a
  running slot. The legacy `worker()` thread must not start a job on its own; it calls
  `store.claim_slot(job_id)`, which atomically (`BEGIN IMMEDIATE`) re-counts active jobs and
  sets `starting` only if the count is below 2. The scheduler uses the same function. This
  closes the race where one legacy and two engineering jobs could otherwise run together.
- **Failure isolation:** each job runs in its own transient unit with its own timeout and
  resource limits. One job failing, timing out, or being cancelled never signals, stops or
  mutates another unit. Scheduler slot accounting is derived from `systemctl show` for each
  known unit on every tick; a vanished or failed unit frees its slot immediately.
- **Optional engineering reservation (off by default):** `ENG_RESERVED_SLOTS=0|1` may reserve
  one slot for engineering jobs when an engineering job is queued. The default is 0 so legacy
  throughput is unchanged; the spec documents the trade-off and does not claim guaranteed
  two-worker engineering execution in either setting.

#### 6.2.2 Job identity and duplicate prevention

- Engineering job id: `eng-` + first 16 hex chars of `sha256("<task_id>:<attempt>")`.
- Bridge idempotency key: `eng:<task_id>:<attempt>` stored in the existing
  `idempotency_key UNIQUE`. Re-submission returns the existing job (HTTP 200,
  `duplicate=true`) and never starts a second unit.
- Unit name: `dsh-<job_id>`; validated `^(task|eng)-[0-9a-f]{12,64}$`.
- A job id whose workspace directory already exists is refused (`workspace_collision`).

#### 6.2.3 Job lifecycle states

`queued → starting → running → completed | failed | timed_out | cancelled | interrupted`

- `completed` = process exited with code 0. **It means only that.** It does not mean reviewed,
  accepted, correct, or merged.
- `starting` covers workspace creation and sandbox smoke checks.
- `running` starts when the unit is active and the main process is alive.
- `timed_out` when systemd reports `Result=timeout`.
- `interrupted` on bridge restart or unit disappearance with no terminal record.
- These states are stored on VM 2 only; VM 1 stores its own `executions.state` mapping
  (§6.5) and never treats a VM 2 state as acceptance.

#### 6.2.4 Detached execution and process tracking

- New `dsh-ctl start <job>`: `systemd-run --no-block --collect` with
  `Type=oneshot`, `RemainAfterExit=yes`, unit `dsh-<job>`, the existing sandbox properties,
  `WorkingDirectory=/data/dsh/workspaces/<job>/tree`, and
  `StandardOutput=append:/data/dsh/jobs/<job>/stdout.log`,
  `StandardError=append:/data/dsh/jobs/<job>/stderr.log` (opened by systemd before the sandbox,
  so output is durable even though `/data` inside the sandbox is private). The two log files
  are pre-created by `dsh-ctl` as `dsh-bridge:dsh-bridge` mode `0640` before the unit starts, so
  systemd appends to files the unprivileged bridge can read.
- `RemainAfterExit` keeps `ExecMainStatus`, `Result` and timing queryable after exit; the
  scheduler finalizes the job, writes the terminal record and calls `systemctl stop` to collect
  the unit.
- `dsh-ctl status <job>` returns a normalized JSON of
  `ActiveState, SubState, Result, ExecMainStatus, ExecMainStartTimestampMonotonic`.
- No PID files; systemd is the process tracker. The bridge never signals processes directly.
- Legacy `dsh-ctl run` and the legacy `worker()` path are unchanged for `/tasks` jobs.

#### 6.2.5 Cancellation and timeouts

- Cancel of a queued job: mark `cancelled`, no unit exists.
- Cancel during `starting` (workspace creation in progress): set `cancel_requested_at`; when
  creation returns, the scheduler records `cancelled`, snapshots if a worktree exists, and
  never starts the unit.
- Cancel of a running job: `systemctl stop dsh-<job>` (SIGTERM to the unit's cgroup,
  then systemd's `KillMode=control-group` default kills children), wait up to 10 s for
  inactive, then finalize `cancelled`. If the unit refuses to stop, state stays `cancelling`
  with an error; VM 1 surfaces it and does not report success.
- Timeout: `RuntimeMaxSec` from the task's `timeout_s`; systemd kills the cgroup; job becomes
  `timed_out`.
- Cancellation verifies the real state (`systemctl show`) before writing `cancelled`; a job is
  never marked cancelled while its main process is alive.

#### 6.2.6 Restart reconciliation

On bridge start, in order:

1. for each `starting/running` job, `systemctl stop dsh-<job>` (never leave orphans);
2. verify inactive (bounded wait); if still active, leave `running` with `error='zombie unit'`
   and alert via `/health`, never write `cancelled`;
3. mark remaining active jobs `interrupted`, never re-run;
4. run snapshot for their workspaces (best effort; failures recorded);
5. rebuild slot accounting from systemd.

No job is ever auto-resubmitted. VM 1 mirrors this: bridge `interrupted` → execution
`interrupted`, task `interrupted`; dependents are not unblocked.

#### 6.2.7 Legacy compatibility

- Existing routes and response shapes for `/tasks*` are frozen. New functionality lives under
  `/jobs*` (engineering) and additive fields on `/health`.
- Legacy jobs use the same two-slot queue with `kind='legacy'`; their execution remains
  `dsh-ctl run` with `communicate()` in a worker thread, so existing behaviour and tests hold.
- `dsh_mcp.py` on VM 1 is untouched and keeps working against `/tasks*`.

#### 6.2.8 Bridge API additions (all on existing port 8000, bearer auth, VM 1 only)

| Method | Path | Purpose |
|---|---|---|
| POST | `/jobs` | create engineering job (idempotent), creates workspace |
| GET | `/jobs/{id}` | job + workspace state, queue position, exit code |
| POST | `/jobs/{id}/cancel` | cancel |
| GET | `/jobs/{id}/logs?stdout_after=&stderr_after=&limit=` | base64 chunks + next offsets + sizes |
| GET | `/jobs/{id}/diff` | structured diff (per-worker) |
| GET | `/jobs/{id}/files?path=` | bounded text file read inside the worktree |
| GET | `/jobs/{id}/artifacts` | artifact list + sha256 |
| GET | `/jobs/{id}/artifacts/{kind}` | artifact bytes |
| GET | `/jobs/{id}/verify` | live workspace verification |
| GET | `/health` | additive: `running_by_kind`, `queued_by_kind`, `slots` |

Request/response schemas are defined in the implementation plan. Limits: 64 KiB per log chunk,
200 KB per file read, 50 files per listing, 10 s handler timeout for reads.

### 6.3 Streaming logs

- **Capture:** systemd writes stdout and stderr to separate durable files. The distinction is
  preserved end-to-end (`stream` field in events).
- **Read:** bridge reads from an offset (positional `os.pread` on Linux, with a seek/read
  fallback so the same code is testable on the laptop), 64 KiB max, returns base64 to survive
  non-UTF-8 bytes, plus `size`, `next`, `eof`.
- **VM 1 ingestion:** one `execution_poller` asyncio loop. For each `running` execution it reads
  new chunks (bounded budget: 64 KiB per stream per tick per execution, tick 2 s), decodes with
  `errors="replace"`, scrubs, writes `execution.output` events with `{stream, offset, text}`,
  and advances `executions.stdout_offset/stderr_offset` in the same transaction as the event
  (so repeated polls never duplicate and never lose offset; at-least-once with offset dedupe).
- **Ordering:** within a stream, events are appended in offset order; across streams and
  lifecycle events, the M1 per-session `seq` is the single total order. Timestamps are UTC.
- **Bounds:** per-event text ≤ 3 500 chars before `add_event`'s 4 000-char cap; per-execution
  event rate capped at 20/s (excess aggregated into a `{count, dropped_bytes}` marker).
- **Large logs:** never buffered whole; files on VM 2 are the durable copy for 7 days.
  VM 1 stores bounded events; full logs are downloadable as artifacts.
- **Backpressure:** if the bridge is unreachable, the poller backs off (2 s → 30 s) and stops
  advancing offsets; data remains on VM 2. No unbounded in-memory queue; at most one pending
  chunk per stream.
- **Security:** scrubbing happens on VM 1 before storage (`scrub()`), plus bridge-side
  best-effort redaction of `Bearer ...`, `sk-...`, `ibssh_...` before returning chunks.
  Logs are never served to clients directly; clients read M1 events. SSE replay works
  unchanged via `Last-Event-ID`/`after`.
- **VM 1 configuration:** `ENG_BRIDGE_URL` (VM 2 port 8000 over Tailscale),
  `ENG_BRIDGE_TOKEN_FILE=/data/eng/bridge-token` (mode 0600, copied from VM 2 during the
  VM2-first deployment), `ENG_POLL_INTERVAL_S=2`, `ENG_DIFF_INTERVAL_S=5`. The systemd unit
  references the token file path only; the token is never placed in the unit file.

### 6.4 Live Git diff monitoring

- **Authority:** Git, via `dsh-ctl diff-json <job>` run as `dsh-runner`; VM 1 never reads
  workspace files directly and never re-implements Git.
- **Per-worker:** `GET /jobs/{id}/diff` returns:
  - `base_commit`, `head`, `branch`, `ahead` (commits since base);
  - `staged`, `unstaged`, `untracked` file lists from `status --porcelain=v2 -z`;
  - per-file `{path, old_path?, status, additions, deletions, binary}` from `--numstat -z`;
  - renames (`R`) and copies (`C`) with old and new paths; deletions included with counts;
  - `binary=true` when numstat is `-`/`-` (no content diff);
  - `commits` (sha, subject, author time) from `git log base..HEAD` when ahead > 0;
  - untracked file contents only when `include_untracked=1`, text-detected (no NUL in first
    8 KiB), ≤ 50 files, ≤ 200 KB each; otherwise `content_omitted` with reason.
- **Path validation:** every path is normalized; absolute paths, `..`, NUL, backslashes, and
  paths resolving outside `tree/` (including symlink escapes via `realpath -e`) are rejected
  with 400. `.git` paths are never returned.
- **Concurrent writes:** a diff is a point-in-time snapshot; if `git status` fails because the
  worker holds `.git/index.lock`, the endpoint retries once after 150 ms, then returns 409
  `index_locked`; VM 1 treats it as transient and retries later. No stale cache is served as
  current.
- **Attribution:** each execution has exactly one workspace/job, so per-worker attribution is
  inherent. The session view (`GET /sessions/{sid}/diff`) queries each execution separately and
  merges as a labelled presentation (worker, branch, base, files); it is not a Git merge and
  never touches another worker's repository from inside a sandbox.
- **Live updates:** while an execution runs, VM 1 polls the diff every 5 s; it emits
  `diff.updated` only when a digest (sorted path+status+counts+head) changes. No per-poll events.
- **Cross-worker safety:** VM 1 calls the bridge per job; the bridge invokes `dsh-ctl` per
  workspace. No request ever names two workspaces.

### 6.5 Execution status vs task acceptance

This is the core M2 correction.

- New `tasks.review_state`: `none | pending | approved | rejected`, default `none`.
- New `executions` table (VM 1) records each attempt and its own state:
  `queued | running | completed | failed | timed_out | cancelled | interrupted | lost`.
- Mapping on terminal bridge state:
  - `completed` → execution `completed`; task **stays `running`**,
    `review_state='pending'`, lease cleared (`claim_token=NULL`, `claim_expires_at=NULL`),
    `claimed_by` retained, `finished_at` not set, event `task.review_pending`.
    Dependents remain blocked because `_all_deps_done` requires `state='done'`.
  - `failed` → execution `failed`; task `failed` + dependents cancelled (existing cascade).
  - `timed_out` → execution `timed_out`; task `failed` with `error='execution timed out'`.
  - `cancelled` → execution `cancelled`; task `cancelled`, dependents cancelled.
  - `interrupted`/`lost` → execution `interrupted`/`lost`; task `interrupted`, dependents
    remain blocked, never resubmitted.
- A task with `review_state='pending'` has no lease, so `_requeue_expired` and
  heartbeat expiry cannot touch it, and `interrupt_inflight` skips it.
- M2 exposes the distinction read-only (`execution`, `review_state` on task responses). The
  decision transition lives in an internal `record_review(c, task_id, decision, actor)` used by
  M3 endpoints; M2 tests exercise it directly. No approval HTTP route is added in M2.
- Cancelling a session cancels `running` review-pending tasks as well (existing session
  semantics), recording `review_state` unchanged and an explicit cancel event.

### 6.6 Artifacts

- M1 has no artifact table. M2 creates `engineering_artifacts` on VM 1:
  `kind` in `patch | untracked | manifest | stdout | stderr | diff`, `name`, `rel_path`,
  `bytes`, `sha256`, `meta`, timestamps, linked to session/task/execution.
- On terminal, VM 1 downloads snapshot files and logs from the bridge with size checks, verifies
  sha256, stores them under `/data/eng/artifacts/<session>/<execution>/` using sanitized names,
  and inserts rows in one transaction. A failed download is recorded as
  `artifact_error` and does not change the execution's factual status.
- Artifacts are immutable; re-download creates a new execution-linked row, never overwrites.
- Bounds: single artifact ≤ 200 MB, total per execution ≤ 500 MB; larger files are described in
  metadata with `truncated=true`.
- Path safety: names are generated (`changes.diff`, `untracked.tar`, `manifest.json`,
  `stdout.log`, `stderr.log`), never taken from worker output.

### 6.7 Events (M1 schema unchanged)

Same `events` table, same `add_event`, same SSE endpoint. New types:

`execution.queued`, `execution.started`, `execution.output`, `execution.completed`,
`execution.failed`, `execution.timed_out`, `execution.cancelled`, `execution.interrupted`,
`execution.lost`, `task.review_pending`, `workspace.ready`, `workspace.snapshot`,
`workspace.missing`, `diff.updated`, `artifact.stored`, `artifact.error`.

Rules: events describe facts that happened, once. No heartbeats, no per-poll events, no
“still running” spam. `execution.output` is the only high-frequency type and is bounded/aggregated
per §6.3.

### 6.8 Database and migrations

All migrations are additive and run in one transaction each, after a consistent backup.

**VM 2 (`tasks.db`):**

```sql
ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'legacy';
ALTER TABLE tasks ADD COLUMN unit_name TEXT;
ALTER TABLE tasks ADD COLUMN stdout_path TEXT;
ALTER TABLE tasks ADD COLUMN stderr_path TEXT;
ALTER TABLE tasks ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE tasks ADD COLUMN workspace_key TEXT;
ALTER TABLE tasks ADD COLUMN cancel_requested_at REAL;
CREATE TABLE IF NOT EXISTS workspaces (
    workspace_key TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE,
    repo_key TEXT NOT NULL,
    repo_url TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_commit_requested TEXT,
    base_commit_resolved TEXT NOT NULL,
    branch TEXT NOT NULL,
    path TEXT NOT NULL,
    state TEXT NOT NULL,
    error TEXT,
    patch_path TEXT,
    untracked_path TEXT,
    manifest_path TEXT,
    snapshot_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_events (
    job_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    PRIMARY KEY (job_id, seq)
);
CREATE INDEX IF NOT EXISTS jobs_status_created ON tasks(status, created_at);
CREATE INDEX IF NOT EXISTS jobs_kind_status ON tasks(kind, status);
```

The `tasks.status` column has no CHECK constraint, so new states need no table rebuild.
Existing rows default to `kind='legacy'`.

**VM 1 (`eng.db`):**

```sql
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    job_id TEXT NOT NULL UNIQUE,
    workspace_key TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_commit TEXT,
    role TEXT NOT NULL,
    state TEXT NOT NULL,
    exit_code INTEGER,
    error TEXT,
    stdout_offset INTEGER NOT NULL DEFAULT 0,
    stderr_offset INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
ALTER TABLE tasks ADD COLUMN review_state TEXT NOT NULL DEFAULT 'none';
ALTER TABLE tasks ADD COLUMN reviewed_by TEXT;
ALTER TABLE tasks ADD COLUMN reviewed_at TEXT;
ALTER TABLE tasks ADD COLUMN execution_id INTEGER REFERENCES executions(id);
CREATE TABLE IF NOT EXISTS engineering_artifacts (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    execution_id INTEGER REFERENCES executions(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS executions_session_state ON executions(session_id, state);
CREATE INDEX IF NOT EXISTS executions_task ON executions(task_id);
CREATE INDEX IF NOT EXISTS artifacts_session_task ON engineering_artifacts(session_id, task_id);
```

SQLite cannot add a CHECK constraint to an existing column; the allowed `review_state` values
are enforced in code and by a `BEFORE UPDATE` trigger created by the migration.

Migration procedure: stop writer → `sqlite3 .backup` to `/data/.../pre-m2-<ts>.db` → run
idempotent migration script (`PRAGMA table_info` guards) → `PRAGMA foreign_key_check` →
`PRAGMA integrity_check` → restart → verify `/health` and counts. Old code is compatible with
the new schema (extra columns/tables ignored), so rollback only needs the old binary plus the
pre-migration DB if a downgrade-write occurs.

### 6.9 Backup and recovery

**Contents added to `vm2-backup.sh`:** bridge `tasks.db` (already), `/data/dsh/jobs/*/meta.json`
and `exit` metadata (not logs), `/data/dsh/snapshots/` (patch/untracked/manifest),
`/etc/dsh/bridge/repos.json`, `/usr/local/sbin/dsh-ctl`, bridge code. Worktrees and
`repo.git` are **not** backed up (size), and the spec says so explicitly.

**Recovery procedure (VM 2 restored):**

1. restore DB + snapshots + config; restart bridge; bridge reconciliation marks every restored
   `running/starting` job `interrupted` and every workspace not present on disk `missing`;
2. VM 1 reconciliation sees `missing`; it never reports the workspace as available, marks the
   execution `interrupted` with `workspace_missing`, and emits `workspace.missing`;
3. the changes themselves are still safe: patch/untracked/manifest are on VM 1 as artifacts and
   on VM 2 snapshots;
4. operator recovery is explicit: `dsh-ctl workspace-recover <job>` recreates `repo.git` from the
   manifest (branch + base SHA; same shallow strategy), applies `changes.diff`, extracts
   `untracked.tar` into `tree/`, verifies with `workspace-verify`, and only then sets
   `retained`. If the source repo or pinned SHA is unavailable, state is `unrecoverable` and
   artifacts remain downloadable from VM 1;
5. automatic retry of the engineering task is never performed; the operator decides in M3/M4.

**Invariant:** metadata may only claim availability after `workspace-verify` succeeds. Every
startup reconciles metadata against the filesystem and systemd.

### 6.10 Security

| Requirement | Design |
|---|---|
| Existing sandbox unchanged | No property relaxed; new `BindPaths` are the same job workspace already bound; `TemporaryFileSystem=/data` still hides everything else |
| `.git` works inside sandbox | Worktree and bare repo live under the bound directory at identical absolute paths |
| Workers cannot read other workers' Git metadata | Separate directories, each sandbox namespace sees only its own bind; 0700 dsh-runner |
| No unrestricted host FS | `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, no `/data` visibility beyond the bind |
| No new ports | `/jobs*` on existing 8000, eng changes on existing 8110, same nftables |
| No coding in FastAPI | FastAPI only validates and delegates; all Git/DSH work is a subprocess of the sandbox or `dsh-ctl` |
| Path traversal / symlinks | `realpath -e` containment for reads, diffs, artifacts; reject `..`, absolute, NUL, backslash, `.git` |
| Secrets | No secrets in args/env of units beyond existing `runner.env`; logs scrubbed on both sides; bridge token only in Authorization headers |
| Worker/workspace ownership | job-id validation, 0700, per-job clone, origin removed, no push, main untouched |
| Cross-worker access | one workspace per request/sandbox; combined diff assembled on VM 1 from separate calls |
| Untrusted output | logs/diffs treated as data, bounded, never executed, stored as JSON strings |
| Legacy preservation | `/tasks*`, `dsh_mcp.py`, one-at-a-time legacy path unchanged |

Residual risks (documented, not weakened): both workers share the `dsh-runner` UID outside the
sandbox (isolation is the mount namespace); DSH itself and its model providers can read prompts;
the reminder worker's text storage is unchanged.

---

## 7. Execution flow (end to end)

1. Client creates session and tasks on VM 1 (M1 API, unchanged).
2. Client calls `POST /tasks/{tid}/execute` (M2). VM 1 atomically requires `state='ready'`,
   sets `running`, `claimed_by='atlas-eng'`, creates `executions` row `queued`, generates
   deterministic job id, emits `execution.queued`.
3. Dispatcher submits to bridge `POST /jobs` (retries idempotently). Bridge records `queued`,
   serializes workspace creation (`starting`), runs smoke checks, then the scheduler starts it
   when a slot is free, writing `running`.
4. Poller streams stdout/stderr into M1 events; diff polls emit `diff.updated` on change.
5. Terminal: bridge writes state + snapshot. VM 1 finalizes execution, downloads artifacts,
   and applies §6.5 mapping. `completed` leaves the task `running` with
   `review_state='pending'`; dependents stay blocked.
6. Cancellation at any point verifies real process state before recording `cancelled`;
   restart marks in-flight work `interrupted` and never re-runs.
7. M3 will consume `review_state` and decide acceptance; nothing in M2 does.

---

## 8. Limits and defaults

| Setting | Value |
|---|---|
| Global slots | 2 |
| Engineering reserved slots | 0 (configurable 0/1) |
| Log chunk | 64 KiB |
| File read | 200 KB |
| Files per listing | 50 |
| Snapshot untracked | 200 MB / 2 000 files |
| Artifact | 200 MB each, 500 MB per execution |
| Workspace retention | 7 days |
| Log retention | 7 days |
| Poll interval | 2 s (logs), 5 s (diff), backoff to 30 s |
| Log events | 20/s per execution, aggregated |
| Job timeout | task `timeout_s`, max 86 400 s (bridge cap unchanged at 7 200 for legacy; engineering cap = min(task, 7 200)) |

---

## 9. Deployment sequence (VM 2 first)

1. Preflight read-only checks (§12), no active jobs.
2. VM 2: back up DB, install new `dsh-ctl` + bridge code + config allowlist, run migration,
   restart bridge, verify legacy smoke + new `/jobs` endpoints + sandbox properties.
3. VM 1: back up DB, copy the bridge token to `/data/eng/bridge-token` (0600), install new eng
   service code + unit (still 127.0.0.1:8110, with `ENG_BRIDGE_URL` / `ENG_BRIDGE_TOKEN_FILE`),
   run migration, restart, run M1 tests + M2 tests.
4. Only then enable M2 routes for use.

Rollback is described in the plan; in short: stop services, restore pre-migration DB copies and
previous code from git, restart, verify health. New schema is additive, so old code runs against
it; the DB restore is only needed if new-code writes occurred.

---

## 10. Test plan (summary; details in the implementation plan)

Disposable fixture repo (`/srv/atlas/test/fixture.git`) with two branches, a tag, and a
known history. No mocked DSH in end-to-end tests; at least one real DSH job runs per suite
(a short prompt that commits a file).

- T1 legacy regression: all existing bridge and M1 tests pass unchanged.
- T2 branch-based workspace creation; `.git`, status, diff, commit inside sandbox.
- T3 exact-commit creation, pinned SHA verified, branch advanced afterwards → still pinned.
- T4 missing branch, force-pushed/missing SHA, unreachable depth → fail closed, job never runs.
- T5 two parallel real DSH jobs: both run, outputs interleave correctly, no cross-visibility.
- T6 two-slot cap under legacy load: engineering gets 0–2 slots, FIFO order observed,
  no preemption; third job waits.
- T7 cancellation of queued and running jobs; unit actually gone; no `completed`.
- T8 timeout kills the real process; state `timed_out`; no success event.
- T9 bridge restart mid-job → `interrupted`, never re-run; snapshot exists; VM 1 reconciles.
- T10 streaming: ordered stdout/stderr, offsets, redaction, replay via SSE, backpressure.
- T11 live diff: modified/new/deleted/renamed/untracked/staged/committed, binary, path
  traversal and symlink escape rejected, per-worker attribution, combined view.
- T12 execution-vs-acceptance: exit 0 → `review_pending`, task still `running`, dependents
  blocked, lease released, restart does not interrupt it; only internal `record_review` moves it.
- T13 artifacts: patch/untracked/manifest/log hashes, VM 1 copies, missing-workspace recovery.
- T14 backup/restore: restore on a copy; missing workspace marked `missing`; recovery applies
  patch and verifies; no metadata claims availability without contents.
- T15 security: worker A cannot see B's workspace or Git metadata; bridge 401; traversal;
  sandbox properties asserted unchanged; no new listening ports.

---

## 11. Open assumptions

- A local bare source repository per `repo_key` is available to `dsh-runner` via
  `/srv/atlas/repos/<key>.git` and listed in `/etc/dsh/bridge/repos.json`. Remote Git hosts and
  credentials are out of scope for M2.
- Git is present in the sandbox image and on VM 2; verified in preflight.
- The deployed eng service path is `/data/eng/service` (from `assistant/atlas-eng.service`).
- SQLite migration scripts run with Python 3.11+ (`sqlite3` module), no external `sqlite3` CLI
  required.
- The user has approved Approach B and the five corrections; the truncated attachment's Test 7
  is covered by §6.10 plus T15.

---

## 12. Read-only preflight (not executed)

Exact commands and what each retrieves. **No SSH is opened until the user explicitly approves.**

**VM 2:**

| Command | Information retrieved |
|---|---|
| `hostname; id; uptime` | Host identity and login user |
| `systemctl is-active dsh-bridge ollama tailscaled docker` | Service health |
| `systemctl show dsh-bridge -p FragmentPath,User,ExecStart,ActiveState,SubState` | Unit path/config drift |
| `ls -ld /data/dsh /data/dsh/bridge /data/dsh/workspaces /data/dsh/homes /data/dsh/results` | Layout and ownership |
| `df -h /data; df -i /data` | Space/inodes for two worktrees |
| `git --version; python3 --version; systemctl --version \| head -1` | Tool availability |
| `ls -l /etc/dsh /etc/dsh/runner.env; ls -l /srv/atlas/repos 2>/dev/null` | Config presence, repo allowlist candidates (no contents) |
| `python3 -c "import sqlite3;c=sqlite3.connect('file:/data/dsh/bridge/tasks.db?mode=ro',uri=True);print(c.execute('select status,count(*) from tasks group by status').fetchall())"` | Current job counts, read-only |
| `python3 -c "import sqlite3;c=sqlite3.connect('file:/data/dsh/bridge/tasks.db?mode=ro',uri=True);print(c.execute('select count(*) from tasks where status in (\"queued\",\"running\")').fetchone())"` | Confirms no active jobs before deploy |
| `journalctl -u dsh-bridge -n 20 --no-pager` | Recent bridge errors |

**VM 1:**

| Command | Information retrieved |
|---|---|
| `hostname; id; uptime` | Host identity |
| `systemctl --user show atlas-eng -p FragmentPath,ExecStart,ActiveState,SubState` | Deployed unit/path |
| `curl -fsS http://127.0.0.1:8110/health` | M1 health (the endpoint is unauthenticated; no token is read or printed) |
| `ls -l /data/eng; df -h /data` | DB/token presence and space |
| `python3 -c "import sqlite3;c=sqlite3.connect('file:/data/eng/eng.db?mode=ro',uri=True);print(c.execute('select state,count(*) from tasks group by state').fetchall())"` | Task counts, read-only |
| `python3 -c "import sqlite3;c=sqlite3.connect('file:/data/eng/eng.db?mode=ro',uri=True);print(c.execute('pragma table_info(tasks)').fetchall())"` | Confirms M1 schema before migration |
| `ss -ltnp \| grep -E '8110\|8000'` | Confirms no new ports |
| `systemctl list-timers --all --no-pager \| grep -iE 'hermes\|atlas'` | Backup timers |
| `sha256sum /data/eng/service/app.py` | Deployed code hash vs repo (6097c18c…) |

---

## 13. Self-review notes

- Placeholders: none; every failure mode has a named state and owner.
- Consistency: bridge states ↔ execution states mapping is total; task `running` without a
  lease is reachable only via `review_pending` and is skipped by all lease logic.
- Scope: no M3 endpoints, no merge/push, no new ports, no sandbox relaxation.
- Ambiguity resolved: engineering concurrency is explicitly 0–2 and not guaranteed; snapshot
  vs worktree backup is explicit; `.git` resolution mechanism is stated.
