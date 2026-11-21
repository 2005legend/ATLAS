# ATLAS M2 deployment and rollback runbook (VM 2 first, then VM 1)

Status: **plan only. Nothing here has been run on production.** Every gate below needs the owner's explicit "go".
Rehearsed on 2026-11-21 against a production-like copy (copy of the real `tasks.db`, same ownership) in `/tmp`.
Expands the "Deployment sequence" and "Rollback" sections of `2026-11-20-atlas-m2-dsh-bridge.md`.

## What the rehearsal proved (and the one thing it caught)

| # | Check | Result |
|---|---|---|
| E1 | New bridge code started on a tree that looks like prod today (`/data/dsh` root-owned, no `snapshots` folder) | **FAILS**: `PermissionError: /data/dsh/snapshots`. The bridge runs as `dsh-bridge` and cannot create it. |
| E2 | `migrate_m2.py --check`, `--apply`, `--check` as `dsh-bridge` with a backup | Pending list shown, applied, then reports nothing pending. DB, `-wal`, `-shm` stay `dsh-bridge`-owned. |
| E3 | Pre-create `snapshots` (root, 0755), start new code on the migrated copy | Starts. 17 legacy rows intact, `/jobs/...` without token returns 401, slots `{limit 2, active 0}`. |
| E4 | Rollback A: old (pre-M2) code on the migrated DB | Works: old `/health`, old `GET /tasks/<id>`, and the old INSERT (no `kind` column) still lands as `kind=legacy`. |
| E5 | Rollback B: restore the pre-migration backup | Integrity ok, 17 rows, no M2 columns or tables. |

Consequence: **step 2 below (pre-create `snapshots`) is mandatory.** Without it the bridge restart crash-loops and the
legacy DSH path is down. Because the migration is additive, a code-only rollback (A) is normally enough; the DB
restore (B) is only for a corrupted DB and discards any M2 rows.

Not rehearsed (needs the real systemd and sudo): restart under the real unit, the real `dsh-ctl` install, sandbox
properties of a real M2 unit. Those are covered by the post-deploy checks and by Task 16.

## Preconditions (all must be true)

- Owner has approved this runbook and the VM 2 window. VM 2 is awake; keep one SSH session open the whole time
  (it can idle-pause mid-procedure).
- No active legacy jobs: `curl -s 127.0.0.1:8000/health` shows `tasks` with 0 queued/running.
- Prerequisites already on prod (done earlier, additive): `/srv/atlas/repos/atlas.git`, `/etc/dsh/bridge/repos.json`,
  `/etc/dsh/bridge/gitconfig`.
- Build under test: branch `eng/m2` at the commit the owner names. Record its hash in NOTES before starting.
- Pre-deploy fingerprints to compare afterwards: bridge `app.py` `c2faf6be27c551af`, `dsh-ctl` `ef0afc00eca5ecc4`.

## GATE 1: VM 2 deploy

All commands on VM 2 as root. `$SRC` is a checkout of `eng/m2` copied over.

1. **Backup first**, and keep the old code for rollback:
   `/usr/local/sbin/vm2-backup.sh && ls -lt /data/backups | head -3`
   `install -d -m 700 /data/backups/pre-m2-code && cp -p /data/dsh/bridge/app.py /usr/local/sbin/dsh-ctl /data/backups/pre-m2-code/`
   `install -d -m 700 -o dsh-bridge -g dsh-bridge /data/dsh/bridge/backups`
2. **Pre-create the root-owned folders (the E1 blocker):**
   `install -d -m 755 -o root -g root /data/dsh/snapshots /data/dsh/jobs`
3. **Dry check of the migration (read-only):**
   `sudo -u dsh-bridge <bridge-venv>/bin/python $SRC/vm2/bridge/migrate_m2.py --db /data/dsh/bridge/tasks.db --backup-dir /data/dsh/bridge/backups --check`
   Expect a pending list and no changes. Abort if it errors.
4. **Install code (old bridge still running).** `dsh-ctl` first (legacy subcommands are unchanged), then bridge
   files with today's owner and modes (check with `ls -l /data/dsh/bridge` first and match):
   `install -m 0755 -o root -g root $SRC/vm2/dsh-ctl /usr/local/sbin/dsh-ctl`
   bridge `*.py` (`app.py store.py jobs.py api_jobs.py workspaces.py logs.py diffs.py migrate_m2.py`) to `/data/dsh/bridge/`
   `install -m 0700 -o root -g root $SRC/vm2/vm2-backup.sh /usr/local/sbin/vm2-backup.sh`
5. **Stop, migrate, start** (one short window; no legacy jobs running):
   `systemctl stop dsh-bridge`
   `sudo -u dsh-bridge <bridge-venv>/bin/python /data/dsh/bridge/migrate_m2.py --db /data/dsh/bridge/tasks.db --backup-dir /data/dsh/bridge/backups --apply`
   `systemctl start dsh-bridge`
6. **Verify (all must pass, otherwise Rollback A):**
   - `systemctl is-active dsh-bridge` is `active`; `journalctl -u dsh-bridge -n 30` has no traceback.
   - `/health`: legacy `tasks` counts unchanged (12 completed, 2 interrupted, 2 timed_out, 1 cancelled at time of
     writing), `slots` is `limit 2, active 0`, `zombie_units` empty.
   - `curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:8000/jobs/eng-0123456789abcdef` is **401**.
   - **Legacy smoke:** submit one trivial legacy DSH task through the normal path and confirm it completes.
   - From VM 1: `curl -s http://100.93.147.107:8000/health` is 200.
   - `sha256sum` of installed `dsh-ctl` equals the repo file.
7. **Soak 24 h** before Gate 2 is proposed: watch `/health` and the daily backup log.

**Abort criteria at any step:** non-zero exit, any traceback in the journal, the legacy smoke task not completing, or
`/health` counts changing. Abort means Rollback A immediately; do not debug in place.

## GATE 2: VM 1 deploy (separate approval, after the soak)

1. Backup: run `hermes-backup.sh`; confirm a fresh archive.
2. **The owner** copies the bridge token (`/data/dsh/bridge/token` on VM 2 to `/data/eng/bridge-token` on VM 1,
   mode 0600). I never read, type or print it.
3. Install `assistant/eng_service/*` to `/data/eng/service/` and the updated `atlas-eng.service` with
   `ENG_BRIDGE_URL=http://100.93.147.107:8000` set; `systemctl --user daemon-reload`.
4. `python migrate_m2.py --check`, then `--apply` (eng DB), then `systemctl --user restart atlas-eng`.
5. Verify: `/health` OK, M1 sessions and task row counts unchanged, 133-test suite green in the venv, poller
   running, one authenticated status call to VM 2 succeeds. A wrong or missing token must show as an outage,
   never as a failed job.

## Rollback

**A. Code-only (default; E4 proved it on the migrated DB):** `systemctl stop dsh-bridge`, restore `app.py` and
`dsh-ctl` from `/data/backups/pre-m2-code/` with the original owner and mode, `systemctl start dsh-bridge`, verify
`/health` and the legacy smoke task. The extra M2 tables and columns are inert for old code; leave `snapshots`
and `jobs` in place. VM 1: restore the previous service files, remove `ENG_BRIDGE_*`, restart `atlas-eng`
(M1 keeps working; the poller is simply off).

**B. DB restore (only if the DB is damaged; loses M2 rows and legacy rows written since the backup):** stop the
bridge, move `tasks.db*` aside (do not delete), copy `/data/dsh/bridge/backups/pre-m2-tasks-*.db` to `tasks.db`,
`chown dsh-bridge:dsh-bridge`, mode 0600, start, verify (E5: integrity ok, row count equals the pre-deploy count).
Deleting the moved-aside files is a separate, confirmed step.

## Rollback rehearsal on the real system (Gate 1b, optional, own approval)

Right after step 6 passes, once: do Rollback A, verify, then redo steps 4 to 6. About 10 minutes; it proves the real
systemd path the /tmp rehearsal could not. Recommended, so the first rollback is not during an incident.

## Decisions to record (NOTES)

- VM 2 first, 24 h soak, VM 1 only after.
- Migrations run as the DB owner (`dsh-bridge`), never root (ownership of `-wal`/`-shm`).
- `snapshots` is pre-created by root. Follow-up: make bridge startup tolerate a missing folder (create or warn) so a
  fresh install cannot crash; not required for this deploy.
- Rollback default is code-only; DB restore is last resort.

## Known open items (not deploy blockers)

- VM 1 `/health` should say "bridge not configured" when `ENG_BRIDGE_URL` is unset.
- VM 2 may idle-pause while jobs are submitted (no wake path for the bridge yet).
- Log redaction is best-effort; residual TOCTOU on `file-read`; both workers share the `dsh-runner` UID.
- Task 16 (`run_e2e.py`, `run_security.py`, real DSH) runs only after Gate 1 and needs its own approval.
