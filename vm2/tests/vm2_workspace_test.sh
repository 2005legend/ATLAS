#!/bin/bash
# Workspace create / verify / snapshot / recover tests for dsh-ctl, in test mode (run as a NON-root user).
#   bash vm2/tests/vm2_workspace_test.sh            (uses a fresh temp root; leaves nothing behind)
# Prints one line per case and "N passed, M failed"; exit 1 if anything failed.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
CTL="$HERE/../dsh-ctl"
[ "$(id -u)" != 0 ] || { echo "run as a non-root user (test mode is ignored for root)"; exit 2; }
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
export DSH_CTL_TEST_ROOT="$T"
mkdir -p "$T/workspaces" "$T/inbox" "$T/snapshots" "$T/srv" "$T/etc"
bash "$HERE/fixture_repo.sh" "$T/srv" >/dev/null
printf '{"repos": {"fixture": "%s"}}\n' "$T/srv/fixture.git" > "$T/etc/repos.json"
SRC="--git-dir=$T/srv/fixture.git"
MAIN=$(git $SRC rev-parse main); FEAT=$(git $SRC rev-parse feature); V1=$(git $SRC rev-parse 'v1^{commit}')
pass=0; fail=0
ok()  { echo "PASS $1"; pass=$((pass+1)); }
bad() { echo "FAIL $1 -- $2"; fail=$((fail+1)); }
echo 0 > "$T/.n"
job() { local n; n=$(( $(cat "$T/.n") + 1 )); echo "$n" > "$T/.n"; printf 'eng-%016x' "$n"; }  # survives $(...)
spec() {  # spec <job> <json>
  mkdir -p "$T/inbox/$1"; printf '%s' "$2" > "$T/inbox/$1/workspace.json"; }
ctl() { python3 "$CTL" "$@"; }
field() { python3 -c 'import json,sys;print(json.loads(sys.stdin.read()).get(sys.argv[1]))' "$1"; }

# 1 branch strategy
j=$(job); spec "$j" '{"repo_key":"fixture","base_branch":"main","base_commit":null,"branch":"atlas/1/backend","max_depth":400}'
o=$(ctl workspace-create "$j"); rc=$?
head=$(git -C "$T/workspaces/$j/tree" rev-parse HEAD 2>/dev/null); br=$(git -C "$T/workspaces/$j/tree" branch --show-current 2>/dev/null)
gitfile=$(cat "$T/workspaces/$j/tree/.git" 2>/dev/null)
remotes=$(git --git-dir="$T/workspaces/$j/repo.git" remote 2>/dev/null)
shallow=$([ -f "$T/workspaces/$j/repo.git/shallow" ] && echo yes)
if [ $rc = 0 ] && [ "$head" = "$MAIN" ] && [ "$br" = "atlas/1/backend" ] && [ "$(echo "$o" | field base_commit_resolved)" = "$MAIN" ] \
   && [[ "$gitfile" == "gitdir: $T/workspaces/$j/repo.git/worktrees/tree" ]] && [ -z "$remotes" ] && [ "$shallow" = yes ]; then
  ok "branch strategy: linked worktree, shallow, no remote, branch created"
else bad "branch strategy" "rc=$rc head=$head br=$br gitfile=$gitfile remotes=$remotes shallow=$shallow"; fi
J1=$j

# 2 exact commit (feature tip, not main)
j=$(job); spec "$j" "{\"repo_key\":\"fixture\",\"base_branch\":\"main\",\"base_commit\":\"$FEAT\",\"branch\":\"atlas/1/qa\",\"max_depth\":400}"
o=$(ctl workspace-create "$j"); rc=$?
[ $rc = 0 ] && [ "$(git -C "$T/workspaces/$j/tree" rev-parse HEAD)" = "$FEAT" ] && ok "exact commit strategy" || bad "exact commit" "rc=$rc $o"

# 3 pinned SHA older than branch tip (v1 = C1, main has advanced twice)
j=$(job); spec "$j" "{\"repo_key\":\"fixture\",\"base_branch\":\"main\",\"base_commit\":\"$V1\",\"branch\":\"atlas/1/old\",\"max_depth\":400}"
o=$(ctl workspace-create "$j"); rc=$?
[ $rc = 0 ] && [ "$(echo "$o" | field base_commit_resolved)" = "$V1" ] && ok "pinned SHA after branch advance uses the pin" || bad "pinned SHA" "rc=$rc $o"

# 4 missing branch
j=$(job); spec "$j" '{"repo_key":"fixture","base_branch":"nope","base_commit":null,"branch":"atlas/1/x","max_depth":400}'
o=$(ctl workspace-create "$j"); rc=$?
[ $rc = 4 ] && [ ! -e "$T/workspaces/$j" ] && ok "missing branch -> exit 4, nothing left behind" || bad "missing branch" "rc=$rc $o"

# 5 unknown SHA -> unreachable, fail closed
j=$(job); spec "$j" '{"repo_key":"fixture","base_branch":"main","base_commit":"0123456789abcdef0123456789abcdef01234567","branch":"atlas/1/x","max_depth":3}'
o=$(ctl workspace-create "$j"); rc=$?
[ $rc = 5 ] && [ ! -e "$T/workspaces/$j" ] && ok "unreachable SHA -> exit 5, no fallback to tip" || bad "unreachable SHA" "rc=$rc $o"

# 6 collision
o=$(ctl workspace-create "$J1"); rc=$?
[ $rc = 7 ] && [ -d "$T/workspaces/$J1/tree" ] && ok "collision -> exit 7, existing workspace untouched" || bad "collision" "rc=$rc $o"

# 7 not allowlisted / path outside / bad input
j=$(job); spec "$j" '{"repo_key":"other","base_branch":"main","branch":"atlas/1/x"}'
ctl workspace-create "$j" >/dev/null; rc1=$?
j=$(job); spec "$j" '{"repo_key":"fixture","repo_url":"/etc","base_branch":"main","branch":"atlas/1/x"}'
ctl workspace-create "$j" >/dev/null; rc2=$?
j=$(job); spec "$j" '{"repo_key":"fixture","base_branch":"main","branch":"../evil"}'
ctl workspace-create "$j" >/dev/null; rc3=$?
python3 "$CTL" workspace-create "../etc" >/dev/null 2>&1; rc4=$?
[ $rc1 = 3 ] && [ $rc2 = 3 ] && [ $rc3 = 2 ] && [ $rc4 = 2 ] && ok "allowlist, repo_url, branch name and job id are enforced" || bad "input validation" "$rc1 $rc2 $rc3 $rc4"

# 8 verify (initial) happy path, then worktree deleted -> fails
o=$(ctl workspace-verify "$J1" --initial); rc=$?
[ $rc = 0 ] && [ "$(echo "$o" | field ok)" = True ] && [ "$(git -C "$T/workspaces/$J1/tree" rev-parse HEAD)" = "$MAIN" ] \
  && ok "verify --initial: scratch commit made and reset to base" || bad "verify initial" "rc=$rc $o"

# 9 snapshot after modify/add/delete, then recover after deleting repo.git + tree
tr="$T/workspaces/$J1/tree"
printf 'def greet():\n    return "hi"\n' > "$tr/src/app.py"; printf 'new\n' > "$tr/new_file.txt"; rm "$tr/README.md"
git -C "$tr" mv old_name.txt renamed.txt
o=$(ctl snapshot "$J1"); rc=$?
files_ok=$(cd "$T/snapshots/$J1" 2>/dev/null && ls changes.diff untracked.tar manifest.json 2>/dev/null | wc -l)
[ $rc = 0 ] && [ "$files_ok" = 3 ] && [ "$(echo "$o" | field untracked_files)" = 1 ] && ok "snapshot writes diff + untracked tar + manifest" || bad "snapshot" "rc=$rc $o"
# the snapshot must not have changed the worker's own index
[ -z "$(git -C "$tr" diff --cached --name-only -- src/app.py new_file.txt)" ] && ok "snapshot leaves the worker's index alone" || bad "snapshot index" "index changed"
rm -rf "$T/workspaces/$J1/repo.git" "$T/workspaces/$J1/tree"
o=$(ctl workspace-recover "$J1"); rc=$?
v=$(ctl workspace-verify "$J1"); vrc=$?
tr="$T/workspaces/$J1/tree"
content_ok=$(grep -q '"hi"' "$tr/src/app.py" && [ -f "$tr/new_file.txt" ] && [ ! -e "$tr/README.md" ] && [ -f "$tr/renamed.txt" ] && echo yes)
[ $rc = 0 ] && [ $vrc = 0 ] && [ "$content_ok" = yes ] && [ "$(echo "$o" | field state)" = retained ] \
  && ok "recover rebuilds repo + worktree with all changes, verify passes" || bad "recover" "rc=$rc vrc=$vrc content=$content_ok $o"

# 10 corrupt patch -> unrecoverable
printf 'garbage' >> "$T/snapshots/$J1/changes.diff"
o=$(ctl workspace-recover "$J1"); rc=$?
[ $rc = 8 ] && [ "$(echo "$o" | field state)" = unrecoverable ] && ok "corrupt snapshot -> unrecoverable" || bad "corrupt snapshot" "rc=$rc $o"

# 11 verify after the worktree is gone
rm -rf "$T/workspaces/$J1/tree"
ctl workspace-verify "$J1" >/dev/null; rc=$?
[ $rc = 10 ] && ok "verify fails when the worktree is missing" || bad "verify missing" "rc=$rc"

echo "$pass passed, $fail failed"
[ $fail = 0 ]
