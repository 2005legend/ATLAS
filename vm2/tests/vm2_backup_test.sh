#!/bin/bash
# Test vm2-backup.sh against REAL VM 2 state with a throwaway output folder (production backups untouched).
#   sudo bash vm2/tests/vm2_backup_test.sh /path/to/vm2-backup.sh
# Creates a fake engineering job (snapshot, metadata, logs, worktree) under /data/dsh, runs the script into a temp
# BACKUP_DIR, checks the archive contents, and removes the fake job and the temp folder.
set -uo pipefail
SCRIPT="${1:?usage: vm2_backup_test.sh <vm2-backup.sh>}"
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 2; }
J="eng-$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
OUT="$(mktemp -d)"
cleanup() { rm -rf "/data/dsh/snapshots/$J" "/data/dsh/jobs/$J" "/data/dsh/workspaces/$J" "$OUT"; rmdir /data/dsh/snapshots 2>/dev/null || true; }
trap cleanup EXIT
pass=0; fail=0
ok()  { echo "PASS $1"; pass=$((pass+1)); }
bad() { echo "FAIL $1 -- $2"; fail=$((fail+1)); }
bash -n "$SCRIPT" && ok "bash -n: syntax is valid" || bad "syntax" "bash -n failed"

had_snap=$([ -d /data/dsh/snapshots ] && echo yes || echo no)
mkdir -p "/data/dsh/snapshots/$J" "/data/dsh/jobs/$J" "/data/dsh/workspaces/$J/tree/src" "/data/dsh/workspaces/$J/repo.git"
echo "diff" > "/data/dsh/snapshots/$J/changes.diff"; echo "{}" > "/data/dsh/snapshots/$J/manifest.json"; echo "tar" > "/data/dsh/snapshots/$J/untracked.tar"
echo '{"job":"x"}' > "/data/dsh/jobs/$J/meta.json"; echo "exit" > "/data/dsh/jobs/$J/exit"
echo "SECRET-LOG-LINE" > "/data/dsh/jobs/$J/stdout.log"; echo "worktree file" > "/data/dsh/workspaces/$J/tree/src/app.py"
echo "objects" > "/data/dsh/workspaces/$J/repo.git/HEAD"

o=$(BACKUP_DIR="$OUT" bash "$SCRIPT" 2>&1); rc=$?
tgz=$(ls "$OUT"/vm2-critical-*.tgz 2>/dev/null | head -1)
[ $rc = 0 ] && [ -n "$tgz" ] && ok "backup ran into the temp folder ($o)" || { bad "run" "rc=$rc $o"; echo "$pass passed, $fail failed"; exit 1; }
list=$(tar -tzf "$tgz")
has() { echo "$list" | grep -q -- "$1"; }
has "data/dsh/snapshots/$J/changes.diff" && has "data/dsh/snapshots/$J/manifest.json" && has "data/dsh/snapshots/$J/untracked.tar" \
  && ok "snapshots (patch, untracked tar, manifest) are archived" || bad "snapshots" "missing"
has "jobs/$J/meta.json" && has "jobs/$J/exit" && ok "per-job metadata and exit record are archived" || bad "metadata" "missing"
! has "stdout.log" && ok "job logs are not archived" || bad "logs" "stdout.log is in the archive"
! has "workspaces/" && ! has "/tree/" && ! has "repo.git" && ok "worktrees and repo.git clones are not archived" || bad "worktrees" "found workspace entries"
missing=""
for f in /data/dsh/bridge/*.py /data/dsh/bridge/token; do has "${f#/}" || missing="$missing $f"; done
n_py=$(ls /data/dsh/bridge/*.py | wc -l)
[ -z "$missing" ] && ok "every bridge module currently deployed ($n_py .py files: legacy, and M2 once deployed) and the token are archived" \
  || bad "bridge code" "not archived:$missing"
has "usr/local/sbin/dsh-ctl" && has "etc/dsh/runner.env" && has "db/bridge-tasks.db" && has "db/freellmapi.db" \
  && ok "dsh-ctl, /etc/dsh, and both databases are still archived" || bad "legacy content" "missing"
has "etc/dsh/bridge/repos.json" && ok "the repo allowlist is archived (via /etc/dsh)" || bad "allowlist" "etc/dsh/bridge/repos.json missing"
[ "$(stat -c %a "$tgz")" = 600 ] && ok "archive is mode 0600 (it contains secrets)" || bad "mode" "$(stat -c %a "$tgz")"
if [ "$had_snap" = no ]; then ok "(snapshots dir did not exist before the test and is removed again)"; fi
echo "$pass passed, $fail failed"
[ $fail = 0 ]
