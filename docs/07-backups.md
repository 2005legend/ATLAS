# 7. Backups and reboots

## Daily backups

Systemd timers with `Persistent=true`, so a backup missed while the VM was paused runs at the next wake.

- **VM 1**: copy `vm1/hermes-backup.sh` to `~/bin/` and the `.service`/`.timer` to `~/.config/systemd/user/`, then
  `systemctl --user enable --now hermes-backup.timer`. It writes a full `hermes backup` (keeps 3) and a small
  critical archive (config, .env, SOUL.md, memories, MCP code, tokens, the engineering service's Python files,
  SQLite copies of the Hermes, assistant and engineering databases, and `/data/eng/artifacts`; keeps 7) to
  `/data/backups/`. Artifacts are the only copy of a worker's patch, so they are archived under `eng/artifacts/`
  in the same tarball.
- **VM 2**: install `vm2/vm2-backup.sh` to `/usr/local/sbin/` (root, 0700) and the units to `/etc/systemd/system/`,
  then `sudo systemctl enable --now vm2-backup.timer`. Root-only archive of the bridge and freellmapi databases,
  `/etc/dsh`, sudoers, firewall, unit files and the freellmapi config. Job workspaces live under
  `/data/dsh/workspaces/` and are not archived; `/data/dsh/snapshots/<job>/` (patch, untracked bundle, manifest)
  is, when the snapshot tree is under the size limit.
- **Laptop**: `laptop/wake-vms.ps1` wakes both VMs (VM 2 first, so VM 1's bridge check finds it awake), checks
  every service, and copies the newest archive from each VM plus a D1 export of the reminders to
  `%USERPROFILE%\hermes-backups\`. Keep that folder out of any git repo: the archives contain keys.

SQLite files are copied with SQLite's backup API, not `cp`, so copies taken while services run are consistent.

**Check:** extract the newest archive to a temp folder and run `PRAGMA integrity_check` on the databases inside;
the archive should also list `eng/artifacts/...` after the first M2 execution.

## M2 schema migration and rollback

Both databases are migrated with an additive script that makes its own pre-migration copy. Stop new work first,
then (VM 2 first):

```bash
# VM 2, with the bridge stopped
sudo -u dsh-bridge sh -c 'cd /data/dsh/bridge && umask 077 && python3 migrate_m2.py \
  --db /data/dsh/bridge/tasks.db --backup-dir /data/backups --check'
sudo -u dsh-bridge sh -c 'cd /data/dsh/bridge && umask 077 && python3 migrate_m2.py \
  --db /data/dsh/bridge/tasks.db --backup-dir /data/backups --apply'

# VM 1, with atlas-eng stopped
cd /data/eng/service && python3 migrate_m2.py --db /data/eng/eng.db --backup-dir /data/backups --check
cd /data/eng/service && python3 migrate_m2.py --db /data/eng/eng.db --backup-dir /data/backups --apply
```

`--check` is read-only and lists what is missing; `--apply` writes a timestamped `pre-m2-*.db` backup, applies
only new tables/columns/indexes in one transaction, then verifies `foreign_key_check` and `integrity_check`.
The service also applies the additive schema at startup, but the CLI is the audited path.

Rollback is code-first: the new schema is additive, so the previous service and bridge code runs unchanged against
a migrated database. Restore `pre-m2-*.db` only if you need to discard M2 writes as well. Stop the poller (the
service) before any restore; tasks that were in flight are marked interrupted and never re-run automatically.

## Reboots

Test it once: `sudo systemctl reboot` on each VM. In this build both came back in about 20 seconds, with
Tailscale, the firewall, Docker (freellmapi on both ports), Ollama, the bridge, the assistant service and the
Hermes gateway all up and Telegram reconnected. What made that work: enabled units, `loginctl enable-linger` for
user services, and Docker waiting for Tailscale.
