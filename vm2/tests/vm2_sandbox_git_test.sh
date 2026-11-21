#!/bin/bash
# In-sandbox Git checks for M2 workspaces. Run as ROOT on VM 2 against a staged dsh-ctl:
#   sudo bash vm2/tests/vm2_sandbox_git_test.sh /path/to/staged/dsh-ctl [repo_key]
# Creates two throwaway eng-<random> workspaces under /data/dsh, runs a probe unit with the exact sandbox
# property block from dsh-ctl, and removes both workspaces and their snapshots at the end.
set -uo pipefail
CTL="${1:?usage: vm2_sandbox_git_test.sh <dsh-ctl> [repo_key]}"; KEY="${2:-atlas}"
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 2; }
rnd() { printf 'eng-%s' "$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')"; }
J=$(rnd); J2=$(rnd)
cleanup() {
  for j in "$J" "$J2"; do
    [[ "$j" =~ ^eng-[0-9a-f]{16}$ ]] || continue
    rm -rf "/data/dsh/workspaces/$j" "/data/dsh/snapshots/$j" "/data/dsh/inbox/$j"
  done
}
trap cleanup EXIT
pass=0; fail=0
ok()  { echo "PASS $1"; pass=$((pass+1)); }
bad() { echo "FAIL $1 -- $2"; fail=$((fail+1)); }
field() { python3 -c 'import json,sys;print(json.loads(sys.stdin.read()).get(sys.argv[1]))' "$1"; }
for j in "$J" "$J2"; do
  install -d -o dsh-bridge -g dsh-bridge -m 0700 "/data/dsh/inbox/$j"
  printf '{"repo_key":"%s","base_branch":"main","base_commit":null,"branch":"atlas/sandbox-test/%s","max_depth":400}' \
    "$KEY" "$j" > "/data/dsh/inbox/$j/workspace.json"
done

o=$(python3 -I "$CTL" workspace-create "$J"); rc=$?
python3 -I "$CTL" workspace-create "$J2" >/dev/null; rc2=$?
WS="/data/dsh/workspaces/$J"
owner=$(stat -c '%U %a' "$WS" 2>/dev/null)
[ $rc = 0 ] && [ $rc2 = 0 ] && [ "$owner" = "dsh-runner 700" ] && ok "two workspaces created, dsh-runner 0700" || bad "create" "rc=$rc/$rc2 owner=$owner $o"

o=$(python3 -I "$CTL" workspace-verify "$J" --initial); rc=$?
[ $rc = 0 ] && [ "$(echo "$o" | field in_sandbox)" = True ] && ok "workspace-verify --initial inside the sandbox" || bad "verify in sandbox" "rc=$rc $o"

PROPS=$(python3 -I -c '
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("ctl", sys.argv[1])
spec = importlib.util.spec_from_loader("ctl", loader); m = importlib.util.module_from_spec(spec); loader.exec_module(m)
print("\n".join(m.sandbox_props(sys.argv[2], sys.argv[2] + "/tree", 60, secrets=False)))' "$CTL" "$WS")
mapfile -t P <<< "$PROPS"
probe=$(systemd-run --quiet --wait --pipe --collect --unit="dsh-probe-$J" "${P[@]}" \
  -p "Environment=HOME=$WS GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null LC_ALL=C PATH=/usr/bin:/bin" \
  /bin/sh -c '
    echo "gitdir=$(git rev-parse --absolute-git-dir)"
    git status --porcelain=v2 >/dev/null && echo status=ok
    git switch -q -c probe && echo switched=$(git branch --show-current)
    echo probe > probe.txt && git add probe.txt && git commit -q -m probe && echo committed=$(git log -1 --format=%s)
    echo "diffstat=$(git diff --stat HEAD~1 | tail -1)"
    mkdir -p /tmp/fp && git format-patch -q -1 -o /tmp/fp && echo "patches=$(ls /tmp/fp | wc -l)"
    echo "visible=$(ls /data/dsh/workspaces | tr "\n" " ")"
    ls /data/dsh/homes >/dev/null 2>&1 && echo homes=visible || echo homes=hidden
    touch /srv/atlas/repos/x 2>/dev/null && echo source=writable || echo source=readonly
    cat /etc/dsh/runner.env >/dev/null 2>&1 && echo secrets=readable || echo secrets=unreadable
  ' 2>&1)
echo "$probe" | sed 's/^/    /'
g() { echo "$probe" | sed -n "s/^$1=//p"; }
[[ "$(g gitdir)" == "$WS/repo.git/worktrees/tree" ]] && ok ".git resolves inside the sandbox" || bad "gitdir" "$(g gitdir)"
[ "$(g status)" = ok ] && [ "$(g switched)" = probe ] && [ "$(g committed)" = probe ] && [ "$(g patches)" = 1 ] \
  && ok "status, switch, commit, diff and format-patch work in the sandbox" || bad "git ops" "$probe"
[ "$(g visible | xargs)" = "$J" ] && ok "a worker sees only its own workspace" || bad "isolation" "visible=$(g visible)"
[ "$(g homes)" = hidden ] && [ "$(g source)" = readonly ] && [ "$(g secrets)" = unreadable ] \
  && ok "no homes, read-only source repo, no secrets" || bad "sandbox boundaries" "homes=$(g homes) source=$(g source) secrets=$(g secrets)"

o=$(python3 -I "$CTL" snapshot "$J"); rc=$?
perm=$(stat -c '%U %a' "/data/dsh/snapshots/$J/changes.diff" 2>/dev/null)
readable=$(runuser -u dsh-bridge -- head -c1 "/data/dsh/snapshots/$J/manifest.json" >/dev/null 2>&1 && echo yes)
[ $rc = 0 ] && [ "$perm" = "dsh-bridge 640" ] && [ "$readable" = yes ] && ok "snapshot owned by dsh-bridge 0640 and readable by the bridge" \
  || bad "snapshot perms" "rc=$rc perm=$perm readable=$readable $o"

echo "$pass passed, $fail failed"
[ $fail = 0 ]
