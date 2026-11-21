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

# 12 diff-json: M / A / D / R / binary / untracked / commits, on a fresh worktree
j=$(job); spec "$j" '{"repo_key":"fixture","base_branch":"main","base_commit":null,"branch":"atlas/1/diff","max_depth":400}'
ctl workspace-create "$j" >/dev/null
tr="$T/workspaces/$j/tree"
printf 'def greet():\n    return "changed"\n' > "$tr/src/app.py"
git -C "$tr" add src/app.py; git -C "$tr" commit -q -m "worker commit"   # one real commit ahead of base
printf 'again\n' >> "$tr/src/app.py"                                   # M unstaged (on top of the commit)
printf 'added\n' > "$tr/added.txt"; git -C "$tr" add added.txt         # A staged
git -C "$tr" rm -q README.md                                           # D staged
git -C "$tr" mv old_name.txt moved.txt                                 # R staged
printf '\x00\x01\x02binary-change\xff' > "$tr/assets/logo.bin"         # M binary, unstaged
printf 'untracked text\n' > "$tr/new_untracked.txt"; printf '\x00bin' > "$tr/new_untracked.bin"
o=$(ctl diff-json "$j" --untracked); rc=$?
res=$(printf '%s' "$o" | python3 -c '
import json,sys
d=json.load(sys.stdin); f={x["path"]:x for x in d["files"]}
checks={
 "ok": d["ok"], "ahead": d["ahead"]==1, "commit": d["commits"][0]["subject"]=="worker commit",
 "modified": f["src/app.py"]["status"]=="M" and f["src/app.py"]["additions"]>=1,
 "added": f["added.txt"]["status"]=="A" and f["added.txt"]["staged"],
 "deleted": f["README.md"]["status"]=="D" and f["README.md"]["deletions"]==1,
 "renamed": f["moved.txt"]["status"]=="R" and f["moved.txt"]["old_path"]=="old_name.txt",
 "binary": f["assets/logo.bin"]["binary"] is True,
 "untracked": d["untracked"]==["new_untracked.bin","new_untracked.txt"],
 "untracked_text": d["untracked_contents"]["new_untracked.txt"]=={"text":"untracked text\n"},
 "untracked_binary": d["untracked_contents"]["new_untracked.bin"]=={"omitted":"binary"},
 "no_git_paths": not any(".git" in p.split("/") for p in list(f)+d["untracked"]),
}
print(" ".join(k for k,v in checks.items() if not v) or "ALL")')
[ $rc = 0 ] && [ "$res" = ALL ] && ok "diff-json: M/A/D/R/binary/untracked/commits and untracked contents" || bad "diff-json" "rc=$rc failed=[$res] $o"

# 13 diff-json while a worker holds .git/index.lock (read-only status, no optional locks); symlinks are not read
touch "$T/workspaces/$j/repo.git/worktrees/tree/index.lock"
lockout=$(ctl diff-json "$j" 2>/dev/null); rc=$?
lock_ok=$(printf '%s' "$lockout" | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["ok"] and len(d["files"])>=4)' 2>/dev/null)
rm -f "$T/workspaces/$j/repo.git/worktrees/tree/index.lock"
ln -s /etc/passwd "$tr/leak"; ln -s ../../../../../../etc "$tr/escape_dir"
o=$(ctl diff-json "$j" --untracked)
leak=$(printf '%s' "$o" | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["untracked_contents"].get("leak"))')
[ "$leak" = "{'omitted': 'not_a_regular_file'}" ] && ok "symlinked untracked file is never read" || bad "symlink" "$leak"
rm -f "$tr/leak" "$tr/escape_dir"
[ $rc = 0 ] && [ "$lock_ok" = True ] && ok "diff-json still answers while the worker holds index.lock" || bad "index.lock" "rc=$rc ok=$lock_ok"

# 14 files-json: 50-file cap, no .git
for i in $(seq 1 60); do printf 'x' > "$tr/bulk_$i.txt"; done
o=$(ctl files-json "$j")
fj=$(printf '%s' "$o" | python3 -c 'import json,sys;d=json.load(sys.stdin);print(len(d["files"]),d["truncated"],d["total"]>50,any(".git" in f["path"].split("/") for f in d["files"]))')
[ "$fj" = "50 True True False" ] && ok "files-json caps at 50 files and hides .git" || bad "files-json" "$fj"

# 14b blob identity: same line counts, different content -> different blob
j2=$(job); spec "$j2" '{"repo_key":"fixture","base_branch":"main","base_commit":null,"branch":"atlas/1/blob","max_depth":400}'
ctl workspace-create "$j2" >/dev/null; t2="$T/workspaces/$j2/tree"
printf 'def greet():\n    return "AAAA"\n' > "$t2/src/app.py"
b1=$(ctl diff-json "$j2" | python3 -c 'import json,sys;print([f for f in json.load(sys.stdin)["files"] if f["path"]=="src/app.py"][0]["blob"])')
printf 'def greet():\n    return "BBBB"\n' > "$t2/src/app.py"
b2=$(ctl diff-json "$j2" | python3 -c 'import json,sys;print([f for f in json.load(sys.stdin)["files"] if f["path"]=="src/app.py"][0]["blob"])')
[ -n "$b1" ] && [ "$b1" != None ] && [ "$b1" != "$b2" ] && ok "diff-json blob changes with content even when line counts do not" || bad "blob identity" "b1=$b1 b2=$b2"

# 14c file-read: regular file ok; .git, traversal, symlinks out of the tree, missing and directories refused
rd() { ctl file-read "$j2" "$1" 2>/dev/null; echo "rc=$?"; }
mkdir -p "$t2/sub"; printf 'hello read\n' > "$t2/sub/ok.txt"; ln -s /etc/passwd "$t2/sub/link_out"; ln -s ok.txt "$t2/sub/link_in"
head -c 300000 /dev/zero | tr '\0' 'a' > "$t2/big.txt"
r_ok=$(rd sub/ok.txt); r_git=$(rd .git); r_git2=$(rd sub/.git/config); r_dot=$(rd ../../etc/passwd); r_abs=$(rd /etc/passwd)
r_out=$(rd sub/link_out); r_in=$(rd sub/link_in); r_none=$(rd nope.txt); r_dir=$(rd sub)
big=$(ctl file-read "$j2" big.txt 2>/dev/null | wc -c)
[ "$r_ok" = $'hello read\nrc=0' ] && [ "$r_git" = rc=2 ] && [ "$r_git2" = rc=2 ] && [ "$r_dot" = rc=2 ] && [ "$r_abs" = rc=2 ] \
  && [ "$r_out" = rc=4 ] && [ "$r_in" = $'hello read\nrc=0' ] && [ "$r_none" = rc=3 ] && [ "$r_dir" = rc=3 ] && [ "$big" = 200001 ] \
  && ok "file-read: regular files only, .git/traversal/absolute/outside-symlink refused, 200 KB cap" \
  || bad "file-read" "ok=[$r_ok] git=$r_git git2=$r_git2 dot=$r_dot abs=$r_abs out=$r_out in=[$r_in] none=$r_none dir=$r_dir big=$big"

# 15 snapshot patch applies cleanly to a fresh clone of the base
j=$(job); spec "$j" '{"repo_key":"fixture","base_branch":"main","base_commit":null,"branch":"atlas/1/patch","max_depth":400}'
ctl workspace-create "$j" >/dev/null; tr="$T/workspaces/$j/tree"
printf 'patched\n' > "$tr/src/app.py"; git -C "$tr" rm -q docs/notes.md; printf '\x00\x01bin\xfe' > "$tr/assets/logo.bin"
ctl snapshot "$j" >/dev/null
fresh="$T/fresh"; git clone -q "$T/srv/fixture.git" "$fresh"
if git -C "$fresh" apply --check --binary "$T/snapshots/$j/changes.diff" 2>/dev/null; then ok "snapshot patch applies cleanly to a fresh clone of the base"
else bad "patch applies" "git apply --check failed"; fi

echo "$pass passed, $fail failed"
[ $fail = 0 ]
