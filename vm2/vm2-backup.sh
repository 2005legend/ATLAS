#!/bin/bash
# Daily VM 2 critical-state backup (root-only; contains secrets): keep 7.
# Engineering (M2) additions: workspace snapshots (patch / untracked tar / manifest), per-job metadata, all bridge
# code (including the M2 modules); /etc/dsh is archived whole, so the repo allowlist and git config are covered.
# NOT included, on purpose: git worktrees and their repo.git clones (large, rebuildable from the snapshot +
# the source repo via `dsh-ctl workspace-recover`) and job logs.
# BACKUP_DIR overrides the output folder (used by tests/vm2_backup_test.sh); retention only ever touches that folder.
set -euo pipefail
umask 077
OUT="${BACKUP_DIR:-/data/backups}"
D=$(date -u +%Y%m%d-%H%M); T=$(mktemp -d)
SNAP_LIMIT_MB=2048
copydb() { python3 -c "import sqlite3,sys;s=sqlite3.connect(sys.argv[1]);d=sqlite3.connect(sys.argv[2]);s.backup(d)" "$1" "$2"; }
mkdir -p "$OUT" "$T/db" "$T/jobs"
copydb /data/dsh/bridge/tasks.db "$T/db/bridge-tasks.db"; copydb /data/freellmapi/data/freeapi.db "$T/db/freellmapi.db"
[ -f /data/freellmapi/data/.encryption-key ] && cp /data/freellmapi/data/.encryption-key "$T/db/"
# per-job metadata only (never logs)
for m in /data/dsh/jobs/*/meta.json /data/dsh/jobs/*/exit; do
  [ -f "$m" ] || continue
  j=$(basename "$(dirname "$m")"); mkdir -p "$T/jobs/$j"; cp "$m" "$T/jobs/$j/"
done
paths=(etc/dsh etc/sudoers.d/dsh-bridge etc/nftables.conf etc/docker/daemon.json
  etc/systemd/system/dsh-bridge.service etc/systemd/system/docker.service.d etc/systemd/system/ollama.service.d
  usr/local/sbin/dsh-ctl data/dsh/bridge/token data/freellmapi/src/.env data/freellmapi/src/compose.override.yml)
for f in /data/dsh/bridge/*.py; do [ -f "$f" ] && paths+=("${f#/}"); done
if [ -d /data/dsh/snapshots ]; then
  used_mb=$(du -sm /data/dsh/snapshots | cut -f1)
  if [ "$used_mb" -le "$SNAP_LIMIT_MB" ]; then paths+=(data/dsh/snapshots)
  else echo "WARNING: /data/dsh/snapshots is ${used_mb} MB (> ${SNAP_LIMIT_MB} MB): skipped in this backup" >&2; fi
fi
tar -czf "$OUT/vm2-critical-$D.tgz" --exclude='tree' --exclude='repo.git' --exclude='.git' \
  -C "$T" db jobs -C / "${paths[@]}"
rm -rf "$T"
ls -1t "$OUT"/vm2-critical-*.tgz | tail -n +8 | xargs -r rm -f
echo "ok $D"
