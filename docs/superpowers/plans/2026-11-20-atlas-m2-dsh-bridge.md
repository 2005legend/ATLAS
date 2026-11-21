# ATLAS M2 — DSH Bridge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development`
> (recommended) or `superpowers:executing-plans` to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Execute engineering tasks from VM 1 on VM 2 through two shared DSH slots, with real
isolated Git worktrees, durable streaming logs, live diffs, honest lifecycle recovery and
artifacts — without changing M1's event/SSE contract, legacy DSH routes, ports or sandbox.

**Architecture:** VM 1 (`atlas-eng`) owns sessions, tasks, review state, executions, artifacts and
events. VM 2 (`dsh-bridge`) owns jobs, workspaces, processes, logs and snapshots. Each worker gets
a private shallow bare repo + genuine linked worktree under one sandbox-bound directory. Jobs run
as detached transient systemd units `dsh-<job>` from a **global two-slot FIFO queue shared with
legacy jobs**. VM 1 polls logs/diffs over the existing authenticated bridge connection and writes
M1 events; clients keep using M1 SSE. Execution `completed` never means task accepted.

**Tech Stack:** Python 3.11, FastAPI, SQLite (WAL), systemd transient units, `systemd-run`,
Bash (`dsh-ctl`), Git (shallow bare clone + linked worktree), pytest, uvicorn.

**Spec:** `ATLAS/docs/superpowers/specs/2026-11-20-atlas-m2-dsh-bridge-design.md`

## Global Constraints

- Implement **M2 only**. No M3 review/approval endpoints, no M4 merge/push, no M5.
- **No new network ports.** Bridge additions on 8000; eng additions on 8110; nftables unchanged.
- **Do not weaken the DSH sandbox.** No new capabilities, binds beyond the job workspace,
  or relaxed systemd properties.
- **Preserve legacy Hermes DSH:** `/tasks*` contracts, `dsh_mcp.py`, one-at-a-time legacy path.
- **Keep the M1 `events` schema and SSE transport.** New event types only.
- Engineering concurrency is **0–2, never guaranteed**; the two slots are shared FIFO with legacy.
- `completed` (exit 0) → execution completed, task stays `running` with
  `review_state='pending'`; never `done`.
- Workspace availability is claimed only after `workspace-verify` succeeds.
- Deployment order: **VM 2 first, VM 1 second**; rollback order: VM 1 first, VM 2 second.
- No implementation code or deployed-file modification until this plan is approved.
  This plan therefore specifies signatures, DDL, payloads, tests and acceptance — not function
  bodies. Executors write the bodies under TDD.
- Test on a copy before touching production DBs. Never touch `pa.db`.

## File Map

### VM 2 (`ATLAS/vm2/`)

| File | Action | Responsibility |
|---|---|---|
| `dsh-ctl` | modify | Add `workspace-create`, `workspace-verify`, `workspace-recover`, `start`, `status`, `snapshot`, `diff-json`, `files-json`; keep `prepare/run/stop/list/read/diff` byte-compatible |
| `bridge/store.py` | create | SQLite access, additive M2 schema, job/workspace CRUD, slot queries |
| `bridge/migrate_m2.py` | create | Idempotent migration CLI with `--check`, `--apply`, backup + integrity checks |
| `bridge/workspaces.py` | create | Write `inbox/<job>/workspace.json`, call `dsh-ctl workspace-create/verify/snapshot`, normalize metadata |
| `bridge/jobs.py` | create | Two-slot FIFO scheduler, start/finalize, cancel, timeout mapping, restart reconciliation |
| `bridge/logs.py` | create | Offset reads, base64 chunks, bridge-side redaction, size/eof |
| `bridge/diffs.py` | create | Normalize `dsh-ctl diff-json`, validate paths, retry `index.lock` |
| `bridge/api_jobs.py` | create | `/jobs*` FastAPI router |
| `bridge/app.py` | modify | Mount router, init migration, start scheduler, additive `/health`, keep legacy routes/worker |
| `bridge/repos.json.example` | create | Allowlist format for `/etc/dsh/bridge/repos.json` |
| `bridge/tests/conftest.py` | create | Temp `DSH_BRIDGE_ROOT`, token, fixture DB, fake `ctl` hook |
| `bridge/tests/test_store.py` | create | Migration idempotency, slot queries, idempotency keys |
| `bridge/tests/test_jobs.py` | create | FIFO/shared slots, cancel, timeout mapping, reconciliation (fake ctl) |
| `bridge/tests/test_logs.py` | create | Offsets, base64, redaction, bounds |
| `bridge/tests/test_diffs.py` | create | Status parsing, renames/binary/untracked, path rejection |
| `bridge/tests/test_api_jobs.py` | create | Auth, `/jobs` lifecycle with fake ctl, legacy regression |
| `vm2-backup.sh` | modify | Add snapshots, job metadata, `repos.json`; still exclude worktrees |
| `tests/fixture_repo.sh` | create | Deterministic fixture bare repo (main, feature, tag) |
| `tests/vm2_workspace_test.sh` | create | Linux/systemd workspace integration suite (run on VM 2) |
| `tests/vm2_sandbox_git_test.sh` | create | In-sandbox `.git`/status/diff/commit checks |

### VM 1 (`ATLAS/assistant/eng_service/`)

| File | Action | Responsibility |
|---|---|---|
| `app.py` | modify | Import/re-export M2 modules, mount router, startup reconcile, skip review-pending in `interrupt_inflight`, include artifacts, keep all M1 endpoints and exported names |
| `ATLAS/assistant/atlas-eng.service` | modify | Add `Environment=ENG_BRIDGE_URL=…` and `Environment=ENG_BRIDGE_TOKEN_FILE=/data/eng/bridge-token`; no token value in the unit |
| `migrate_m2.py` | create | Idempotent schema apply/check + pre-backup |
| `m2_schema.py` | create | `ensure_m2_schema(conn)`, DDL constants, `schema_meta` |
| `bridge_client.py` | create | Typed HTTP client to bridge `/jobs*` with retries/timeouts |
| `executions.py` | create | Submit, poll loop, finalize, reconcile, review-state mapping, `record_review` |
| `diffs.py` | create | Per-execution and session diff aggregation, change digest |
| `artifacts.py` | create | Download/verify/store artifacts, DB rows, path safety |
| `m2_routes.py` | create | `POST /tasks/{tid}/execute`, `GET /executions*`, `GET /sessions/{sid}/diff`, artifacts routes |
| `conftest.py` | create | One `ENG_ROOT` for all tests, token file |
| `test_app.py` | modify (1 line) | Respect pre-set `ENG_ROOT` from conftest |
| `test_m2_schema.py` | create | Migration idempotency, trigger, FK |
| `test_m2_executions.py` | create | Execute, finalize mapping, review separation, cancel/reconcile |
| `test_m2_streaming.py` | create | Poller offsets, events, SSE replay, backpressure |
| `test_m2_diffs.py` | create | Aggregation, digest change-only events |
| `test_m2_artifacts.py` | create | Hash verify, bounds, path safety |
| `test_m2_routes.py` | create | Auth, status codes, read-only fields |
| `ATLAS/vm1/hermes-backup.sh` | modify | Include `/data/eng/artifacts` and encryption/key checks |
| `tests/m2/run_e2e.py` | create | Real-DSH end-to-end suite against VM 1 + VM 2 |
| `tests/m2/run_security.py` | create | Cross-worker, traversal, port, sandbox assertions |

### Docs

`ATLAS/docs/04-vm2-worker.md`, `06-security.md`, `07-backups.md`, `README.md`, `NOTES` lines for
backups/deploy — modify after code verification.

---

## Task 0: Preflight gate (no code)

**Files:** none modified.

- [ ] **Step 1: Present the read-only preflight commands from spec §12 and wait for explicit SSH approval.**
- [ ] **Step 2: On approval, run VM 2 commands from spec §12; record outputs.**
  Required evidence: `pending/active` job count = 0; `dsh-bridge`, `ollama`, `tailscaled` active;
  `git --version` present; `/data` space ≥ 2× largest repo; `/srv/atlas/repos` readable by
  `dsh-runner`; `/etc/dsh/bridge/repos.json` absent or valid.
- [ ] **Step 3: Run VM 1 commands; record outputs.**
  Required: `atlas-eng` active; schema matches M1 (no `executions` table, no `review_state`);
  port 8110 only on loopback; backup timer exists; code hash `6097c18c…`.
- [ ] **Step 4: Stop if any prerequisite fails; report before changing anything.**

---

## Task 1: Fixture repo and test harness

**Files:**
- Create: `ATLAS/vm2/tests/fixture_repo.sh`
- Create: `ATLAS/vm2/bridge/tests/conftest.py`
- Create: `ATLAS/vm2/bridge/tests/__init__.py`
- Create: `ATLAS/vm2/bridge/pytest.ini`

**Interfaces:**
- `fixture_repo.sh <target-dir>`: creates `<target>/fixture.git` (bare) with:
  `main` at commit C3, `feature` at C2, tag `v1` at C1, one deleted file, one renameable file,
  a binary blob (`assets/logo.bin`), and a deterministic author/time.
- `conftest.py` session fixture `bridge_root(tmp_path_factory)`:
  creates `bridge/token` = `test-token`, `bridge/tasks.db`, `inbox/`, `jobs/`, `workspaces/`,
  `snapshots/`; sets `DSH_BRIDGE_ROOT` before importing `bridge.app`; yields the root.
- Fixture `client(bridge_root)`: `TestClient(bridge.app)`; header
  `{"Authorization": "Bearer test-token"}`.
- Fixture `fake_ctl(monkeypatch)`: replaces `app.ctl`/`jobs.ctl` with a recorder returning
  scripted `CompletedProcess`; exposes `.calls` and `.script(job, status_json)`.

- [ ] **Step 1: Write `fixture_repo.sh` and a smoke test asserting branches/tag/SHAs**
  Test: `bash tests/fixture_repo.sh "$tmp" && git --git-dir="$tmp/fixture.git" branch --list`
  contains `main`, `feature`; `git tag` contains `v1`; `git rev-parse main` ≠ `git rev-parse feature`.
- [ ] **Step 2: Run it; expect PASS locally (Git Bash) and on VM 2.**
- [ ] **Step 3: Add `conftest.py`/`pytest.ini`; write `test_harness_smoke.py` asserting
  `/health` 200 and `/tasks` 401 without token.**
- [ ] **Step 4: Run `python -m pytest vm2/bridge/tests -q`; expect 2 passed.**
- [ ] **Step 5: Commit** `test(m2): add fixture repo and bridge test harness`.

---

## Task 2: VM 2 additive schema and migration

**Files:**
- Create: `ATLAS/vm2/bridge/store.py`
- Create: `ATLAS/vm2/bridge/migrate_m2.py`
- Create: `ATLAS/vm2/bridge/tests/test_store.py`
- Modify: `ATLAS/vm2/bridge/app.py` (call `store.init_schema()` inside `init_db`)

**Interfaces:**
- `store.connect(db_path) -> sqlite3.Connection` (WAL, `busy_timeout`, `foreign_keys`).
- `store.init_schema(conn) -> None` — idempotent, additive:
  `ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'legacy'`; `unit_name`, `stdout_path`,
  `stderr_path`, `meta_json TEXT NOT NULL DEFAULT '{}'`, `workspace_key`,
  `cancel_requested_at REAL`; `CREATE TABLE workspaces` (fields in spec §6.1.1/§6.1.2 plus
  `patch_path`, `untracked_path`, `manifest_path`, `snapshot_at`, `error`); `CREATE TABLE job_events`
  (`job_id, seq, type, payload, created_at`, PK `(job_id,seq)`);
  indexes `(status, created_at)` and `(kind, status)`; `schema_meta(key TEXT PRIMARY KEY, value TEXT)`
  with `m2_applied`.
- `store.active_count(conn) -> int` — `status IN ('starting','running')`.
- `store.next_queued(conn) -> Row | None` — `status='queued' ORDER BY created_at, task_id LIMIT 1`.
- `store.by_idem(conn, key)`, `store.create_job(conn, row)`, `store.transition(conn, job_id, from_, to, **fields) -> bool`
  (compare-and-set), `store.add_event(conn, job_id, type, payload)`, `store.workspace_set(conn, key, **fields)`.
- `migrate_m2.py --db PATH --backup-dir DIR [--check|--apply]`: backup with
  `sqlite3.Connection.backup`, apply, `PRAGMA foreign_key_check`, `PRAGMA integrity_check`,
  prints `applied`/`pending`.

- [ ] **Step 1: Write `test_store.py`: applies schema twice; asserts columns exist, legacy rows
  are `kind='legacy'`, `ALTER` is skipped on second run, `schema_meta.m2_applied='1'`,
  `job_events` PK rejects duplicate seq, `next_queued` honours FIFO tie-break.**
- [ ] **Step 2: Run; expect FAIL (module/attributes missing).**
- [ ] **Step 3: Implement `store.init_schema` with `PRAGMA table_info` guards and
  `BEGIN IMMEDIATE`; implement the CLI.**
- [ ] **Step 4: Run `python -m pytest vm2/bridge/tests/test_store.py -q`; expect PASS.**
- [ ] **Step 5: Run CLI against a copy of a real `tasks.db` (preflight copy) in `--check` mode;
  expect `pending`, unchanged hash.**
- [ ] **Step 6: Commit** `feat(m2): additive bridge schema and migration CLI`.

---

## Task 3: Workspace creation, verification and recovery in `dsh-ctl`

**Files:**
- Modify: `ATLAS/vm2/dsh-ctl`
- Create: `ATLAS/vm2/tests/vm2_workspace_test.sh`
- Create: `ATLAS/vm2/tests/vm2_sandbox_git_test.sh`

**Interfaces:**
- `dsh-ctl workspace-create <job>`: validates `JOB_RE=^(task|eng)-[0-9a-f]{12,64}$`, reads
  `/data/dsh/inbox/<job>/workspace.json` (`repo_key`, `repo_url`, `base_branch`, `base_commit`,
  `branch`, `max_depth`), enforces `repo_url` under `/srv/atlas/repos/` and key match via
  `/etc/dsh/bridge/repos.json`; creates `workspaces/<job>/{repo.git,tree}`; clone strategies
  per spec §6.1.2; removes `origin`; creates worktree and branch; sets local identity; `chown -R
  dsh-runner:dsh-runner`; mode `0700`; runs smoke checks; writes `workspace.json` atomically
  (tmp+rename); on failure writes `state=failed` + error and removes the partial directory.
  Exit codes: `0` ok, `2` invalid input, `3` repo unavailable, `4` branch missing,
  `5` commit unreachable/missing, `6` git failure, `7` collision.
- `dsh-ctl workspace-verify <job>`: JSON `{ok, branch, head, base, git_dir, worktree, clean}`;
  all Git commands as `dsh-runner`; fails if `.git` doesn't resolve inside the workspace.
- `dsh-ctl workspace-recover <job>`: requires `snapshots/<job>/{manifest.json,changes.diff,untracked.tar}`;
  recreates repo/worktree at the manifest's base, applies patch (`git apply --binary`), extracts
  tar (path-checked), verifies; sets `state=retained` only on success, `unrecoverable` otherwise.
- All workspace Git commands run as `dsh-runner` (`runuser`) with
  `-c safe.directory=<workspace>`; no global Git config is written. `repo.git` and `tree` are
  `0700 dsh-runner`. The bridge never runs Git in a workspace; it only reads snapshots/logs
  after `chown`.
- Test-only root override: `DSH_CTL_TEST_ROOT` honoured **only when `id -u != 0`**; ignored as
  root.
- Existing subcommands (`prepare`, `run`, `stop`, `list`, `read`, `diff`) unchanged.

- [ ] **Step 1: Write `vm2_workspace_test.sh` covering: branch creation; exact commit creation;
  pinned SHA after branch advance; missing branch; SHA absent beyond `max_depth`; collision;
  verify happy path; verify after deleting the worktree → non-zero; recover after deleting
  `repo.git`+`tree` → verify ok; recover with corrupt patch → `unrecoverable`.**
- [ ] **Step 2: Run on VM 2 staging (`DSH_CTL_TEST_ROOT=/tmp/m2ws bash tests/vm2_workspace_test.sh`);
  expect FAIL before implementation.**
- [ ] **Step 3: Implement the subcommands; use `runuser -u dsh-runner -- git ...`; never `rm -rf`
  a path unless it is `realpath`-confirmed under the test/prod root.**
- [ ] **Step 4: Re-run; expect PASS. Also `bash -n dsh-ctl`.**
- [ ] **Step 5: Write `vm2_sandbox_git_test.sh`: launches a short-lived unit with the same sandbox
  properties, then inside it asserts `git rev-parse --git-dir`, `git status --porcelain=v2`,
  `git switch -c probe`, commit, `git diff HEAD~1`, `git format-patch`, and that
  `ls /data/dsh/workspaces` shows only its own job.**
- [ ] **Step 6: Run on VM 2; expect PASS. Commit** `feat(m2): private shallow workspaces in dsh-ctl`.

---

## Task 4: Detached job start, status, snapshot and diff helpers

**Files:**
- Modify: `ATLAS/vm2/dsh-ctl`
- Create: `ATLAS/vm2/tests/vm2_job_test.sh`

**Interfaces:**
- `dsh-ctl start <job>`: requires verified workspace; creates
  `/data/dsh/jobs/<job>/{stdout.log,stderr.log,meta.json}` with `stdout.log`/`stderr.log`
  pre-created as `dsh-bridge:dsh-bridge` mode `0640` (so the bridge can read what systemd
  appends); `systemd-run --no-block --collect
  --unit=dsh-<job> --property=Type=oneshot --property=RemainAfterExit=yes
  --property=StandardOutput=append:<root>/jobs/<job>/stdout.log
  --property=StandardError=append:<root>/jobs/<job>/stderr.log` plus the existing sandbox
  properties, `RuntimeMaxSec` from `meta.json`, `WorkingDirectory=workspaces/<job>/tree`,
  `ExecStart=/bin/sh -c 'exec /opt/npm/bin/dsh headless "$(cat $HOME/prompt.txt)"'`.
  Exit non-zero if unit already exists or workspace not verified.
- `dsh-ctl status <job>`: JSON `{active_state, sub_state, result, exit_code, started_monotonic}`.
- `dsh-ctl stop <job>`: existing `systemctl stop` plus bounded wait; JSON result.
- `dsh-ctl snapshot <job>`: isolated index (`GIT_INDEX_FILE` in job dir), writes
  `snapshots/<job>/changes.diff`, `untracked.tar`, `manifest.json` (spec §6.1.7); runs as
  `dsh-runner` with `-c safe.directory=<tree>`, then `chown dsh-bridge:dsh-bridge` + mode
  `0640`; atomic writes; prints JSON with sha256 and counts.
- `dsh-ctl diff-json <job> [--untracked]`: JSON per spec §6.4; uses
  `status --porcelain=v2 -z`, `diff --numstat -z HEAD`, `log --format`, `diff --binary`;
  rejects paths outside `tree`; exits `9` on `index.lock` after one retry.
- `dsh-ctl files-json <job>`: bounded listing (`path,size,mode,sha256?`), 50 files, skips `.git`.

- [ ] **Step 1: Write `vm2_job_test.sh`: start a 5 s job; status transitions
  active(running)→active(exited)→inactive after stop; timeout job → `result=timeout`;
  cancel → inactive; snapshot after a modification/new/deleted file → patch applies cleanly to
  a fresh clone of the base and untracked tar contains the new file; diff-json reports
  `M/A/D/R`, binary, commits; files-json enforces the 50-file cap.**
- [ ] **Step 2: Run on VM 2 staging; expect FAIL.**
- [ ] **Step 3: Implement; reuse the existing sandbox property block verbatim in a function so
  `run` and `start` cannot drift.**
- [ ] **Step 4: Re-run; expect PASS; `bash -n`.**
- [ ] **Step 5: Commit** `feat(m2): detached DSH jobs, snapshots and diff JSON`.

---

## Task 5: Bridge scheduler, lifecycle and reconciliation

**Files:**
- Create: `ATLAS/vm2/bridge/jobs.py`
- Create: `ATLAS/vm2/bridge/workspaces.py`
- Create: `ATLAS/vm2/bridge/tests/test_jobs.py`
- Modify: `ATLAS/vm2/bridge/app.py` (transactional `tx()` helper, `init_db` migration, scheduler start)

**Interfaces:**
- `jobs.Scheduler(root, store, ctl_fn, tick_s=1.0)`:
  `start()`, `stop()`, `tick_once()`, `submit(spec) -> job_id`, `cancel(job_id)`,
  `job_view(job_id) -> dict`, `reconcile_startup()`.
- `store.claim_slot(conn, job_id) -> bool`: the **single slot authority**. In one
  `BEGIN IMMEDIATE` transaction it counts `starting/running` jobs and, if below 2, moves the
  job to `starting`. Both the scheduler and the legacy `worker()` call this; neither starts a
  unit without it. This prevents three concurrent jobs (one legacy + two engineering).
- Shared-slot policy: scheduler starts `next_queued()` (global FIFO) only after `claim_slot`
  succeeds; optional `ENG_RESERVED_SLOTS=1` promotes the oldest engineering job when it is the
  only slot conflict. Slot truth comes from `status` of every non-terminal job each tick;
  vanished/failed units free slots.
- `submit`: idempotency key `eng:<task_id>:<attempt>`; deterministic job id
  `eng-<sha256[:16]>`; refuses if a workspace dir exists; inserts `queued`, creates
  `inbox/<job>/workspace.json` + `prompt.txt`; workspace creation happens in `starting`, then
  `start`.
- Cancel during `starting`: `cancel_requested_at` is set; after workspace creation returns the
  scheduler finalizes `cancelled`, snapshots if possible, and never starts the unit.
- Terminal mapping: exit 0 → `completed`; nonzero → `failed`; `Result=timeout` →
  `timed_out`; cancel requested and inactive → `cancelled`; disappeared without record →
  `interrupted`. Snapshot best effort; `snapshot_error` recorded, workspace kept `retained`.
- `reconcile_startup`: stop units for `starting/running`, verify inactive, mark
  `interrupted`, snapshot, never resubmit. A still-active zombie stays `running` with
  `error='zombie unit'` and is surfaced by `/health`.
- Additive `/health` fields only.

- [ ] **Step 1: Write `test_jobs.py` with fake `ctl_fn` and a temp root: FIFO across kinds;
  cap=2; third waits; **a legacy start attempt while two engineering jobs run is refused by
  `claim_slot`**; one failure does not affect the other; cancel queued, during `starting`, and
  running; timeout mapping; startup reconciliation stops and interrupts; resubmission returns the
  same job; collision refused; `snapshot_error` doesn't change terminal state.**
- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement scheduler and workspace glue; use `BEGIN IMMEDIATE` compare-and-set for
  every transition; scheduler must be single-threaded and idempotent per tick.**
- [ ] **Step 4: Run; expect PASS.**
- [ ] **Step 5: Commit** `feat(m2): shared two-slot FIFO job scheduler`.

---

## Task 6: Bridge `/jobs` API, logs and legacy regression

**Files:**
- Create: `ATLAS/vm2/bridge/logs.py`
- Create: `ATLAS/vm2/bridge/api_jobs.py`
- Create: `ATLAS/vm2/bridge/tests/test_logs.py`
- Create: `ATLAS/vm2/bridge/tests/test_api_jobs.py`
- Modify: `ATLAS/vm2/bridge/app.py`

**Interfaces:**
- `logs.read_stream(root, job, stream, offset, limit=65536) -> dict`:
  `{data_b64, size, next, eof}`; positional read (`os.pread` on Linux, seek/read fallback for
  laptop tests); offset > size → reset to 0 with `resync=true`;
  best-effort redaction of `Bearer …`, `sk-…`, `ibssh_…` on the decoded text.
- Router endpoints (bearer auth): `POST /jobs`, `GET /jobs/{id}`, `POST /jobs/{id}/cancel`,
  `GET /jobs/{id}/logs`, `GET /jobs/{id}/verify`, `GET /jobs/{id}/artifacts`,
  `GET /jobs/{id}/artifacts/{kind}`; 404 unknown; 409 invalid transition/collision;
  422 bad input; 503 bridge busy creating workspace.
- `POST /jobs` body: `{task_id, attempt, session_id, repo_key, base_branch, base_commit,
  branch, prompt, timeout_s, input_files}`; response `{job_id, state, duplicate, workspace}`.
- Artifact download streams with `sha256`, `Content-Length`, cap 200 MB.
- Legacy `/tasks*` contracts untouched. The legacy `worker()` loop is changed **only** to claim
  a slot via `store.claim_slot` before `run_task`, to wait (leave the job `queued`) when no slot
  is free, and to take only the globally oldest queued job (if it is engineering, the worker
  waits rather than skipping ahead). One worker thread, same response shapes, same
  `communicate()` path.

- [ ] **Step 1: Write `test_logs.py`: binary-safe UTF-8, distinct streams, offset monotonicity,
  `resync`, 64 KiB cap, redaction, empty file.**
- [ ] **Step 2: Write `test_api_jobs.py`: 401; submit idempotent (second 200 `duplicate=true`);
  status shape; cancel queued; logs through fake files; artifacts list/download hash; verify
  delegates to ctl; `/health` additive fields; legacy endpoint smoke (`POST /tasks` with fake
  ctl still works, one worker thread unchanged) **and a two-slot test proving the legacy worker
  waits when engineering occupies both slots**.**
- [ ] **Step 3: Run; expect FAIL.**
- [ ] **Step 4: Implement router/logs; keep all handlers non-blocking (`run_in_threadpool` for
  file/subprocess I/O).**
- [ ] **Step 5: Run; expect PASS.**
- [ ] **Step 6: Commit** `feat(m2): /jobs API with durable log streaming`.

---

## Task 7: Bridge diff endpoint and path security

**Files:**
- Create: `ATLAS/vm2/bridge/diffs.py`
- Create: `ATLAS/vm2/bridge/tests/test_diffs.py`
- Modify: `ATLAS/vm2/bridge/api_jobs.py`

**Interfaces:**
- `diffs.normalize(raw: dict) -> dict` producing spec §6.4 shape
  (`base`, `head`, `branch`, `ahead`, `staged[]`, `unstaged[]`, `untracked[]`, `files[]`,
  `commits[]`, `digest`).
- `diffs.validate_path(root, rel) -> Path` using `os.path.realpath` containment; rejects
  absolute, `..`, NUL, backslash, `.git`, symlink escape.
- `GET /jobs/{id}/diff?include_untracked=0|1`: calls `dsh-ctl diff-json`, one retry on exit 9,
  then 409 `index_locked`; 200 with `stale=false`.
- `GET /jobs/{id}/files?path=…`: uses `dsh-ctl files-json` + bounded read; 200 KB cap.

- [ ] **Step 1: Write `test_diffs.py` with real fixture output vectors (status v2 -z, numstat -z):
  modified, added, deleted, renamed, copied, binary, untracked; path traversal
  (`../../etc/passwd`), absolute, symlink escape, `.git/config` → rejected; digest changes only
  when content/status changes; `index_locked` → 409.**
- [ ] **Step 2: Run; expect FAIL.**
- [ ] **Step 3: Implement normalization/validation and route.**
- [ ] **Step 4: Run; expect PASS. Commit** `feat(m2): live diff API with strict path validation`.

---

## Task 8: VM 2 backup changes

**Files:**
- Modify: `ATLAS/vm2/vm2-backup.sh`

- [ ] **Step 1: Add to the archive: `/data/dsh/snapshots`, `/data/dsh/jobs/*/meta.json`,
  `/data/dsh/jobs/*/exit` (if present), `/etc/dsh/bridge/repos.json`, updated bridge code and
  `dsh-ctl`. Keep logs and worktrees excluded; cap snapshots with `tar --exclude` patterns for
  `.git` and `tree`.**
- [ ] **Step 2: Verify on a copy: `bash -n`, run with a temp backup root, list archive entries;
  assert no `workspaces/` entries and snapshots present.**
- [ ] **Step 3: Commit** `chore(m2): back up workspace snapshots and job metadata`.

---

## Task 9: VM 1 schema, review state and test harness

**Files:**
- Create: `ATLAS/assistant/eng_service/m2_schema.py`
- Create: `ATLAS/assistant/eng_service/migrate_m2.py`
- Create: `ATLAS/assistant/eng_service/conftest.py`
- Create: `ATLAS/assistant/eng_service/test_m2_schema.py`
- Modify: `ATLAS/assistant/eng_service/app.py` (startup `ensure_m2_schema`)
- Modify: `ATLAS/assistant/eng_service/test_app.py` (only: use existing `ENG_ROOT` if set)

**Interfaces:**
- `ensure_m2_schema(conn)`: creates `executions` (columns per spec §6.8), adds
  `review_state TEXT NOT NULL DEFAULT 'none'`, `reviewed_by`, `reviewed_at`,
  `execution_id INTEGER REFERENCES executions(id)`; creates `engineering_artifacts`; indexes;
  `schema_meta`; `BEFORE UPDATE OF review_state` trigger rejecting values outside
  `none|pending|approved|rejected`; idempotent via `PRAGMA table_info`.
- `conftest.py`: session temp root, writes `token`, sets `ENG_ROOT`, yields `client`.
- `migrate_m2.py --db … --backup-dir … [--check|--apply]` with backup + integrity checks.

- [ ] **Step 1: Write `test_m2_schema.py`: apply twice; assert tables/columns/indexes; insert task
  with default `review_state='none'`; trigger rejects `bogus`; FK `executions.task_id` enforced.**
- [ ] **Step 2: Add `conftest.py`, and change only the root setup in `test_app.py` to
  `_tmp = Path(os.environ.get("ENG_ROOT") or tempfile.mkdtemp())`, writing the token only if it
  is absent (`os.environ["ENG_ROOT"] = str(_tmp)` retained). Test files then share one app/DB.**
- [ ] **Step 3: Run full existing suite (`python -m pytest -q`); expect PASS for all 29 M1 tests
  before adding new tests.**
- [ ] **Step 4: Implement schema + startup hook; keep `ROOT`, `TOKEN`, `DB_PATH`, `tx`, `scrub`,
  `add_event`, `interrupt_inflight`, `claim_task`, `event_lines` importable from `app`.**
- [ ] **Step 5: Run; expect PASS. Commit** `feat(m2): execution/artifact schema and review state`.

---

## Task 10: VM 1 bridge client

**Files:**
- Create: `ATLAS/assistant/eng_service/bridge_client.py`
- Create: `ATLAS/assistant/eng_service/test_m2_bridge_client.py`

**Interfaces:**
- `BridgeClient(base_url, token, timeout=10, retries=3)` with
  `submit(spec) -> dict`, `status(job_id) -> dict`, `logs(job_id, stdout_after, stderr_after, limit) -> dict`,
  `cancel(job_id) -> dict`, `diff(job_id, include_untracked=False) -> dict`,
  `verify(job_id) -> dict`, `artifacts(job_id) -> dict`, `download(job_id, kind, dest) -> dict`.
- Deterministic job id helper `job_id_for(task_id, attempt)` producing `eng-<16 hex>`; idempotency
  key `eng:<task_id>:<attempt>`.
- Retries only on connection errors/5xx/429 for idempotent calls; POST submit retries with the
  same key. Raises `BridgeUnavailable`, `BridgeConflict`, `BridgeNotFound`.
- Base URL/token from `ENG_BRIDGE_URL` and `ENG_BRIDGE_TOKEN_FILE` (default
  `/data/eng/bridge-token`, mode 0600) at startup; tests monkeypatch the module attributes.
  The service unit references only the file path; the token is never in the unit or process
  arguments on VM 1.

- [ ] **Step 1: Write tests against a local stub HTTP server (stdlib `http.server` in a thread):
  auth header present; retry then success; 409 surfaces; download streams to temp and validates
  sha256; job id determinism.**
- [ ] **Step 2: Run; expect FAIL. Step 3: implement. Step 4: PASS.**
- [ ] **Step 5: Commit** `feat(m2): typed bridge client`.

---

## Task 11: Execution finalize, review separation, reconciliation

**Files:**
- Create: `ATLAS/assistant/eng_service/executions.py`
- Create: `ATLAS/assistant/eng_service/test_m2_executions.py`
- Modify: `ATLAS/assistant/eng_service/app.py` (startup reconciliation, router import)

**Interfaces:**
- `start_execution(c, task_id, actor) -> execution`: requires task `ready`; sets task
  `running`, `claimed_by='atlas-eng'`, no lease; inserts execution `queued`; emits
  `execution.queued`. Raises 409 otherwise.
- `apply_terminal(c, execution, bridge_state, exit_code, error)`: mapping exactly spec §6.5.
  On `completed`: task unchanged except `review_state='pending'`; clear
  `claim_token/claim_expires_at`; keep `state='running'`; emit `task.review_pending`.
  On `failed/timed_out`: task `failed`, cascade dependents. `cancelled`: task `cancelled` +
  cascade. `interrupted/lost`: task `interrupted` (no cascade cancel of dependents; they remain
  blocked).
- `record_review(c, task_id, decision, actor)`: only `pending` + `running`; `approved` → task
  `done`, `finished_at`, `_unblock_dependents`; `rejected` → `failed` + cascade; emits
  `task.reviewed`. Not exposed over HTTP in M2.
- `reconcile_startup(c) -> int`: for each non-terminal execution, ask bridge; update; unknown
  workspace → `lost` + `workspace.missing`; **run before `interrupt_inflight`**, which must
  skip `review_state='pending'` and executions still confirmed running.
- `poller` entry `poll_once()` and async `run_forever()` (Task 12 wires streaming).

- [ ] **Step 1: Write tests: execute from `ready`; reject from `pending/done`; completed leaves
  task `running`/`pending` with no lease; `_requeue_expired` ignores it; `interrupt_inflight`
  skips it; dependents remain blocked until `record_review('approved')`; rejection cascades;
  failed/timeout/ cancelled mappings; restart reconciliation with stub bridge running/completed/
  failed/missing; never resubmits.**
- [ ] **Step 2: Run; expect FAIL. Step 3: implement. Step 4: PASS.**
- [ ] **Step 5: Commit** `feat(m2): execution lifecycle and review separation`.

---

## Task 12: Streaming poller and SSE integration

**Files:**
- Modify: `ATLAS/assistant/eng_service/executions.py`
- Create: `ATLAS/assistant/eng_service/test_m2_streaming.py`
- Modify: `ATLAS/assistant/eng_service/app.py` (start/stop poller in lifespan)

**Interfaces:**
- `ingest_logs(c, execution, stdout_after, stderr_after) -> (new_stdout, new_stderr)`:
  bridge chunk → decode (`errors='replace'`) → split into ≤3 500-char pieces → `add_event(...,
  'execution.output', payload={stream, offset, text})`; update offsets in the same transaction;
  aggregate above 20 events/s into `{count, dropped_bytes}`; dedupe by `(job, stream, offset)`.
- Poller: one task; per execution lock; 2 s tick; connection failure → no offset advance,
  exponential backoff to 30 s, `execution.stream_lag` event once per episode; bridge 404 →
  terminal reconciliation, not retry forever.
- Lifecycle events `execution.started` on first observed `running`; terminal event once.

- [ ] **Step 1: Write tests with a stub bridge serving two chunks per stream: event order,
  stream labels, offsets persisted, replay produces no duplicates, SSE `after=` returns them in
  seq order, 20/s cap aggregates, bridge outage keeps offsets, recovery resumes exactly once.**
- [ ] **Step 2: Run; expect FAIL. Step 3: implement. Step 4: PASS, including M1 SSE tests.**
- [ ] **Step 5: Commit** `feat(m2): stream bridge logs into M1 events`.

---

## Task 13: Diff aggregation and routes

**Files:**
- Create: `ATLAS/assistant/eng_service/diffs.py`
- Create: `ATLAS/assistant/eng_service/test_m2_diffs.py`
- Create: `ATLAS/assistant/eng_service/m2_routes.py` (diff + execution routes)
- Modify: `ATLAS/assistant/eng_service/app.py` (mount router)

**Interfaces:**
- `execution_diff(execution) -> dict` — bridge per job, add `execution_id`, `task_id`, `worker`.
- `session_diff(session_id) -> dict` — `{workers: [per-execution], combined: {
  files_by_path, conflicts: [paths touched by >1 worker]}}`; presentation merge only.
- `digest(diff) -> str` (sha256 of sorted path/status/counts/head).
- Poll loop emits `diff.updated` only when digest changes (5 s).
- Routes: `GET /executions/{eid}/diff`, `GET /sessions/{sid}/diff` with
  `include_untracked=0|1`; 404 unknown; 409 `index_locked` passthrough; auth required.

- [ ] **Step 1: Write tests with stub bridge: two workers, same file → conflict flagged; no
  cross-call mixing; digest stable across identical payloads; event emitted once per change;
  binary/deleted/renamed preserved; 409 surfaces.**
- [ ] **Step 2–5: fail → implement → pass → commit** `feat(m2): per-worker and session diffs`.

---

## Task 14: Artifacts

**Files:**
- Create: `ATLAS/assistant/eng_service/artifacts.py`
- Create: `ATLAS/assistant/eng_service/test_m2_artifacts.py`
- Modify: `ATLAS/assistant/eng_service/m2_routes.py`

**Interfaces:**
- `store_artifacts(c, execution, bridge) -> list[dict]`: downloads `patch`, `untracked`,
  `manifest`, `stdout`, `stderr`, `diff`; verifies sha256/length; writes
  `/data/eng/artifacts/<sid>/<eid>/<name>` (tmp+rename); inserts rows; emits
  `artifact.stored`; failures emit `artifact.error` and do not alter execution state.
- Bounds: 200 MB/file, 500 MB/execution; oversize → metadata-only row `truncated=true`.
- `artifact_path(c, artifact_id) -> Path` verifies row path is under the artifacts root.
- Routes: `GET /executions/{eid}/artifacts`, `GET /artifacts/{id}` (download, correct
  `Content-Disposition`, no traversal).

- [ ] **Step 1: Write tests: hash mismatch rejected; oversize truncated; path row tampering
  rejected; download headers; duplicate finalize doesn't duplicate rows.**
- [ ] **Step 2–5: fail → implement → pass → commit** `feat(m2): durable execution artifacts`.

---

## Task 15: Startup integration and M1 regression

**Files:**
- Modify: `ATLAS/assistant/eng_service/app.py`
- Create: `ATLAS/assistant/eng_service/test_m2_startup.py`

- [ ] **Step 1: Wire order in startup: `init_db` → `ensure_m2_schema` → `reconcile_startup`
  (bridge consulted) → `interrupt_inflight` (skips review-pending and confirmed-running) →
  start poller; stop poller on shutdown.**
- [ ] **Step 2: Test: review-pending task survives restart as `running/pending`; confirmed
  running execution is reattached, not interrupted; unknown execution becomes `lost`; bridge
  unavailable → no false success and no re-run.**
- [ ] **Step 3: Run the entire M1 suite unchanged; expect 29 passed + M2 tests.**
- [ ] **Step 4: Commit** `feat(m2): restart-safe startup reconciliation`.

---

## Task 16: End-to-end and security suites (real DSH, VM 1 + VM 2)

**Files:**
- Create: `ATLAS/tests/m2/run_e2e.py`
- Create: `ATLAS/tests/m2/run_security.py`
- Create: `ATLAS/tests/m2/README.md`

- [ ] **Step 1: `run_e2e.py`** (uses `ENG_BASE`, `ENG_TOKEN`, short prompts):
  1. fixture session/tasks; execute two tasks concurrently; assert both jobs exist on bridge,
     both produce `execution.output` events and terminal executions, exit 0 → tasks
     `running/review_pending`, dependents still blocked;
  2. diff shows committed file from each worker with correct attribution;
  3. cancel a third queued job under load → `cancelled`, never `completed`;
  4. timeout a job (`timeout_s=10`, sleeping prompt) → `timed_out`, real unit gone;
  5. restart bridge mid-job → `interrupted`, no rerun, snapshot present;
  6. restore copy: delete a workspace → bridge+VM1 mark `missing`, artifacts downloadable,
     `workspace-recover` restores and verifies;
  7. exactly two concurrent units at peak; third waits; no port changes.
- [ ] **Step 2: `run_security.py`**: worker A cannot `ls` B's workspace/Git metadata;
  `.git`/status/diff/checkout/commit work in A; traversal/symlink attempts 400;
  bridge unauthenticated 401; sandbox unit properties match M1 baseline (assert each property);
  `nft` rules unchanged; `dsh-runner` still blocked from Tailscale; `pa.db` untouched.
- [ ] **Step 3: Run both on staging VMs; expect PASS; attach outputs to the plan completion
  record.**
- [ ] **Step 4: Commit** `test(m2): real-DSH end-to-end and security suites`.

---

## Task 17: Docs, backup wiring and deployment procedure

**Files:**
- Modify: `ATLAS/docs/04-vm2-worker.md`, `06-security.md`, `07-backups.md`, `README.md`
- Modify: `ATLAS/vm1/hermes-backup.sh`
- Modify: `ATLAS/NOTES` (backup/deploy lines only; no secrets added)

- [ ] **Step 1: Update docs with workspace layout, `.git` mechanism, shared-slot policy,
  execution-vs-acceptance, recovery, new endpoints, limits.**
- [ ] **Step 2: Add `/data/eng/artifacts` to the VM 1 backup; verify with `bash -n` and a dry-run
  listing.**
- [ ] **Step 3: Update `assistant/atlas-eng.service` with `ENG_BRIDGE_URL` and
  `ENG_BRIDGE_TOKEN_FILE`; document copying the bridge token to `/data/eng/bridge-token`
  (0600) during the VM2-first deployment.**
- [ ] **Step 4: Commit** `docs(m2): operations, recovery and backup updates`.

---

## Task 18: Final verification and handoff

- [ ] **Step 1: Run locally:** `cd ATLAS && python -m pytest vm2/bridge/tests -q` and
  `cd assistant/eng_service && python -m pytest -q`; both green.
- [ ] **Step 2: Run VM 2 suite on staging:** workspace/sandbox/job tests; then VM 1 suite; then
  e2e and security.
- [ ] **Step 3: Verify hashes of unchanged legacy contracts** (`/tasks*` responses, `dsh_mcp.py`,
  `test_app.py` behaviour), no new ports (`ss -ltn`), sandbox properties diff empty.
- [ ] **Step 4: Produce the completion report with test output, migration logs, rollback
  rehearsal result. Stop and await approval before production deployment.**

---

## Migration strategy

### VM 2 (`tasks.db`)

1. Preconditions: 0 `queued/running` jobs; bridge stopped; copy of DB at
   `/data/backups/pre-m2-tasks-<ts>.db` via `sqlite3.Connection.backup`.
2. `python3 migrate_m2.py --db /data/dsh/bridge/tasks.db --backup-dir /data/backups --apply`
   (script backs up again, then applies additive DDL in one transaction).
3. Checks: `PRAGMA foreign_key_check` empty, `PRAGMA integrity_check` = `ok`,
   `schema_meta.m2_applied='1'`, counts unchanged.
4. Start bridge; verify `/health` and legacy `/tasks` smoke before any M2 job.

### VM 1 (`eng.db`)

1. Preconditions: no active executions (`executions` absent pre-migration means none by
   definition); atlas-eng stopped; backup to `/data/backups/pre-m2-eng-<ts>.db`.
2. `python3 migrate_m2.py --db /data/eng/eng.db --backup-dir /data/backups --apply`
   (or let startup `ensure_m2_schema` do it after the backup; the script is the audited path).
3. Checks: task counts unchanged; all tasks `review_state='none'`; integrity ok; trigger exists.
4. Start; run M1 tests against a copy; then M2 tests.

### Compatibility

Old code ignores new columns/tables, so a code-only rollback is safe. DB restore is used only
to discard M2 writes during a full rollback.

---

## Deployment sequence (VM 2 first)

1. Task 0 preflight; confirm no active jobs; announce maintenance window.
2. VM 2: backup → install `dsh-ctl` (root, `0755`) → install `bridge/*.py` → install
   `/etc/dsh/bridge/repos.json` → migration → `systemctl restart dsh-bridge` → verify health,
   legacy smoke, new `/jobs` 401 without token, sandbox properties.
3. VM 1: backup → copy the bridge token to `/data/eng/bridge-token` (0600) → install
   `assistant/eng_service/*` to `/data/eng/service` and the updated `atlas-eng.service` →
   migration → `systemctl --user restart atlas-eng` → verify health, M1 suite, M2 suite.
4. Run e2e/security on demand; only then use M2 routes.

## Rollback (VM 1 first, then VM 2)

1. Stop M2 usage; cancel any queued executions.
2. VM 1: `systemctl --user stop atlas-eng`; restore
   `/data/eng/service` from `git -C ATLAS checkout <prev> -- assistant/eng_service` (or the
   pre-deploy tarball); restore `pre-m2-eng-<ts>.db` if M2 writes must be discarded; start;
   verify `/health` and M1 tests.
3. VM 2: stop bridge; `systemctl stop 'dsh-eng-*'` (only M2 units); restore `bridge/*.py`
   and `dsh-ctl` from the pre-deploy copy; restore `pre-m2-tasks-<ts>.db`; restart; verify
   legacy `/tasks`; leave M2 workspaces/snapshots on disk for manual recovery (do not delete).
4. Confirm no new ports and sandbox properties unchanged.
5. Record rollback rehearsal output in the completion report.

## Test plan matrix

| ID | Coverage | Where |
|---|---|---|
| T1 | Legacy bridge `/tasks*`, legacy worker, `dsh_mcp.py` | bridge tests + VM 2 staging |
| T2–T4 | Workspace creation strategies, `.git` in sandbox, failure modes | `vm2_workspace_test.sh`, `vm2_sandbox_git_test.sh` |
| T5–T6 | Two real parallel jobs, shared-slot FIFO, cap, isolation | `run_e2e.py`, `test_jobs.py` |
| T7–T9 | Cancel, timeout, restart/interrupt, no rerun | `vm2_job_test.sh`, `run_e2e.py` |
| T10 | Streaming, ordering, offsets, replay, redaction, backpressure | `test_m2_streaming.py` |
| T11 | Diff completeness, path security, attribution, conflicts | `test_diffs.py`, `test_m2_diffs.py` |
| T12 | Execution vs acceptance, lease clearing, dependents blocked | `test_m2_executions.py` |
| T13–T14 | Artifacts, hashes, bounds, backup/restore, missing workspace | `test_m2_artifacts.py`, `run_e2e.py` |
| T15 | Cross-worker/Git isolation, ports, sandbox properties | `run_security.py` |

## Risks and mitigations

- **Legacy/engineering start race** — a single atomic `claim_slot` gates every start; the legacy
  worker waits when both slots are taken. Covered by T5–T6.
- **Shared slots delay engineering jobs** — documented, 0–2 not guaranteed; `/health`
  exposes queue and running-by-kind; optional reserved slot.
- **SQLite write contention (bridge poller + scheduler)** — single-writer `BEGIN IMMEDIATE`
  transactions, WAL, short critical sections; offsets committed with events.
- **Shallow fetch by SHA unsupported by some servers** — ancestor + deepening fallback, then
  fail closed; never full clone.
- **Systemd unit collection races** — `RemainAfterExit` + scheduler reads before stop; terminal
  state written in one transaction; restart reconciliation.
- **Snapshot size** — caps and `snapshot_error`; workspace retained, never cleaned, when
  snapshot is missing.
- **VM 2 restore loses worktrees** — snapshots in backup + VM 1 artifacts; explicit recovery
  command; metadata marked `missing`, never falsely available.

## Execution handoff

After approval, execute with `superpowers:subagent-driven-development` (fresh subagent per task,
review between tasks) or `superpowers:executing-plans` (batch with checkpoints). Do not deploy
to production VMs until Task 0 preflight is approved and the rollback rehearsal passes.
