#!/bin/bash
# Detached job tests for dsh-ctl start/status/stop, using REAL systemd units and the real sandbox, with a stub
# `dsh` binary (the prompt is run as a shell command) so no model is called.
#   sudo bash vm2/tests/vm2_job_test.sh /path/to/dsh-ctl [repo_key]
# Creates throwaway eng-<random> jobs under /data/dsh and removes them, their units and logs at the end.
set -uo pipefail
SRC_CTL="${1:?usage: vm2_job_test.sh <dsh-ctl> [repo_key]}"; KEY="${2:-atlas}"
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 2; }
STUB=/usr/local/bin/atlas-stub-dsh
WORK="$(mktemp -d)"; CTL="$WORK/dsh-ctl"
sed -e "s#^DSH_BIN = .*#DSH_BIN = \"$STUB\"#" -e "s#^CODER = .*#CODER = \"/nonexistent\"#" "$SRC_CTL" > "$CTL"
grep -q "^DSH_BIN = \"$STUB\"" "$CTL" || { echo "could not stage dsh-ctl with the stub"; exit 2; }
printf '#!/bin/sh\n# test stub for `dsh headless <prompt>`: run the prompt as a shell command\nexec /bin/sh -c "$2"\n' > "$STUB"
chmod 0755 "$STUB"
JOBS_MADE=()
rnd() { printf 'eng-%s' "$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')"; }
cleanup() {
  for j in "${JOBS_MADE[@]}"; do
    [[ "$j" =~ ^eng-[0-9a-f]{16}$ ]] || continue
    systemctl stop "dsh-$j.service" >/dev/null 2>&1; systemctl reset-failed "dsh-$j.service" >/dev/null 2>&1
    rm -rf "/data/dsh/workspaces/$j" "/data/dsh/snapshots/$j" "/data/dsh/inbox/$j" "/data/dsh/jobs/$j" "/data/dsh/homes/$j"
  done
  if [ -f "$WORK/legacy.id" ]; then
    L=$(cat "$WORK/legacy.id")
    if [[ "$L" =~ ^task-[0-9a-f]{12}$ ]]; then rm -rf "/data/dsh/workspaces/$L" "/data/dsh/homes/$L" "/data/dsh/inbox/$L"; fi
  fi
  rm -f "$STUB"; rm -rf "$WORK"
}
trap cleanup EXIT
pass=0; fail=0
ok()  { echo "PASS $1"; pass=$((pass+1)); }
bad() { echo "FAIL $1 -- $2"; fail=$((fail+1)); }
field() { python3 -c 'import json,sys;print(json.loads(sys.stdin.read()).get(sys.argv[1]))' "$1"; }
ctl() { python3 -I "$CTL" "$@"; }
mkjob() {  # mkjob <prompt-shell-command> -> prints job id; creates inbox + workspace
  local j; j=$(rnd); echo "$j" >> "$WORK/jobs.list"
  install -d -o dsh-bridge -g dsh-bridge -m 0700 "/data/dsh/inbox/$j"
  printf '{"repo_key":"%s","base_branch":"main","base_commit":null,"branch":"atlas/job-test/%s","max_depth":400}' "$KEY" "$j" > "/data/dsh/inbox/$j/workspace.json"
  printf '%s' "$1" > "/data/dsh/inbox/$j/prompt.txt"; chown dsh-bridge:dsh-bridge "/data/dsh/inbox/$j/prompt.txt"
  ctl workspace-create "$j" >/dev/null || { echo "workspace-create failed for $j" >&2; return 1; }
  echo "$j"
}
state() { ctl status "$1" | field "$2"; }
wait_state() {  # wait_state <job> <field> <value> <seconds>
  local end=$((SECONDS + $4)); while [ $SECONDS -lt $end ]; do [ "$(state "$1" "$2")" = "$3" ] && return 0; sleep 0.5; done; return 1; }
# jobs are created inside $(...) subshells, so collect them from a file for cleanup
JOBS_MADE=(); trap 'mapfile -t JOBS_MADE < "$WORK/jobs.list" 2>/dev/null; cleanup' EXIT

# 1 normal job: running -> exited(success), logs split by stream, file written in the worktree
J=$(mkjob 'echo out-line; echo err-line >&2; sleep 4; echo done > result.txt')
o=$(ctl start "$J" 600); rc=$?
sleep 1.5; s1=$(state "$J" active_state)/$(state "$J" sub_state)
wait_state "$J" sub_state exited 20; s2=$(state "$J" active_state)/$(state "$J" sub_state); code=$(state "$J" exit_code); res=$(state "$J" result)
so=$(cat "/data/dsh/jobs/$J/stdout.log"); se=$(cat "/data/dsh/jobs/$J/stderr.log")
[ $rc = 0 ] && [ "$s1" = active/running ] && [ "$s2" = active/exited ] && [ "$code" = 0 ] && [ "$res" = success ] \
  && ok "job runs (active/running) then finishes (active/exited, exit 0, success)" || bad "normal job" "rc=$rc s1=$s1 s2=$s2 code=$code res=$res $o"
[ "$so" = "out-line" ] && [ "$se" = "err-line" ] && ok "stdout and stderr land in separate, bridge-readable files" || bad "logs" "stdout=[$so] stderr=[$se]"
perm=$(stat -c '%U %a' "/data/dsh/jobs/$J/stdout.log"); readable=$(runuser -u dsh-bridge -- head -c1 "/data/dsh/jobs/$J/stdout.log" >/dev/null 2>&1 && echo yes)
[ "$perm" = "dsh-bridge 640" ] && [ "$readable" = yes ] && ok "log files owned by dsh-bridge 0640" || bad "log perms" "$perm readable=$readable"
[ "$(cat /data/dsh/workspaces/$J/tree/result.txt 2>/dev/null)" = done ] && ok "the worker wrote inside its own worktree" || bad "worktree write" "missing result.txt"
d=$(ctl diff-json "$J"); [ "$(echo "$d" | python3 -c 'import json,sys;print(json.load(sys.stdin)["untracked"])')" = "['result.txt']" ] && ok "diff-json sees the new file while the unit is still active(exited)" || bad "diff-json after job" "$d"
ctl snapshot "$J" >/dev/null && [ -s "/data/dsh/snapshots/$J/manifest.json" ] && ok "snapshot after the job" || bad "snapshot" "no manifest"

# 2 duplicate start refused while the unit exists; stop frees it
ctl start "$J" 600 >/dev/null; rc=$?
[ $rc = 11 ] && ok "second start while the unit exists -> exit 11" || bad "duplicate start" "rc=$rc"
o=$(ctl stop "$J"); rc=$?
[ $rc = 0 ] && [ "$(echo "$o" | field stopped)" = True ] && [ "$(state "$J" active_state)" = inactive ] && ok "stop collects the exited unit -> inactive" || bad "stop exited" "rc=$rc $o"

# 3 non-zero exit -> failed result with the real exit code
J2=$(mkjob 'echo boom >&2; exit 7')
ctl start "$J2" 600 >/dev/null; wait_state "$J2" active_state failed 15
[ "$(state "$J2" exit_code)" = 7 ] && [ "$(state "$J2" result)" = exit-code ] && ok "non-zero exit is reported (exit 7, result exit-code)" || bad "failing job" "code=$(state "$J2" exit_code) result=$(state "$J2" result)"
ctl stop "$J2" >/dev/null

# 4 cancel a running job (and its child processes)
J3=$(mkjob 'sleep 300 & sleep 300; echo never > never.txt')
ctl start "$J3" 600 >/dev/null; sleep 2
cg=$(systemctl show "dsh-$J3.service" -p ControlGroup --value); procs=$(cat /sys/fs/cgroup"$cg"/cgroup.procs 2>/dev/null | wc -l)
o=$(ctl stop "$J3"); rc=$?
[ $rc = 0 ] && [ "$(state "$J3" active_state)" != active ] && [ "$procs" -ge 2 ] && [ ! -e /data/dsh/workspaces/$J3/tree/never.txt ] \
  && ok "cancel stops the unit and all $procs processes in its cgroup" || bad "cancel" "rc=$rc procs=$procs $o"

# 5 timeout -> Result=timeout
J4=$(mkjob 'sleep 120')
ctl start "$J4" 30 >/dev/null; wait_state "$J4" result timeout 50
[ "$(state "$J4" result)" = timeout ] && ok "RuntimeMaxSec timeout -> result=timeout" || bad "timeout" "result=$(state "$J4" result) active=$(state "$J4" active_state)"
ctl stop "$J4" >/dev/null

# 6 start refuses an unverified workspace and a bad timeout
J5=$(mkjob 'echo x'); rm -rf "/data/dsh/workspaces/$J5/tree"
ctl start "$J5" 600 >/dev/null; rc1=$?; ctl start "$J" 5 >/dev/null; rc2=$?
[ $rc1 = 10 ] && [ $rc2 = 2 ] && ok "start refuses a missing worktree (10) and a bad timeout (2)" || bad "start guards" "rc=$rc1/$rc2"

# 8 the LEGACY path Hermes uses today still works end to end with this dsh-ctl: prepare -> run -> list -> read -> diff
LEG="task-$(head -c6 /dev/urandom | od -An -tx1 | tr -d ' \n')"; echo "$LEG" > "$WORK/legacy.id"
install -d -o dsh-bridge -g dsh-bridge -m 0700 "/data/dsh/inbox/$LEG" "/data/dsh/inbox/$LEG/files"
printf '%s' 'echo legacy-ok > legacy.txt; cat seed.txt >> legacy.txt' > "/data/dsh/inbox/$LEG/prompt.txt"
printf 'seed-line\n' > "/data/dsh/inbox/$LEG/files/seed.txt"; chown -R dsh-bridge:dsh-bridge "/data/dsh/inbox/$LEG"
ctl prepare "$LEG" >/dev/null 2>&1; p_rc=$?
ctl run "$LEG" 60 >/dev/null 2>&1; r_rc=$?
l_out=$(ctl list "$LEG" 2>/dev/null); rd_out=$(ctl read "$LEG" legacy.txt 2>/dev/null); d_out=$(ctl diff "$LEG" 2>/dev/null)
[ $p_rc = 0 ] && [ $r_rc = 0 ] && echo "$l_out" | grep -q '^legacy.txt' && echo "$l_out" | grep -q '^seed.txt' \
  && [ "$rd_out" = $'legacy-ok\nseed-line' ] && echo "$d_out" | grep -q 'legacy-ok' \
  && ok "legacy prepare/run/list/read/diff work end to end in the real sandbox" || bad "legacy path" "prepare=$p_rc run=$r_rc list=[$l_out] read=[$rd_out]"

# 7 the legacy stop contract still works for task-* ids (silent, exit 0)
out7=$(ctl stop task-000000000000 2>&1); rc=$?
[ $rc = 0 ] && [ -z "$out7" ] && ok "legacy stop task-* is still silent and exits 0" || bad "legacy stop" "rc=$rc out=[$out7]"

echo "$pass passed, $fail failed"
[ $fail = 0 ]
