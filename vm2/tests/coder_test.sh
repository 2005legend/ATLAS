#!/bin/bash
# The launcher with stand-in engines: order, fallback, clean retry, no key leak. No root, no network.
set -u
C=$(cd "$(dirname "$0")/.." && pwd)/coder; T=$(mktemp -d); fails=0
ok() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1: expected [$3], got [$2]"; fails=$((fails+1)); fi; }
n=0
fresh() {      # as in real jobs: a linked worktree whose git data lies outside it
  n=$((n+1)); git init -q "$T/src$n"; cd "$T/src$n"; git config user.name t; git config user.email t@t
  echo a > a; git add a; git commit -qm a; git worktree add -q -b job "$T/w$n"; cd "$T/w$n"
}
mkdir -p "$T/home"; echo "do it" > "$T/home/prompt.txt"
cat > "$T/oc" <<'X'
#!/bin/bash
echo "key=${FREELLMAPI_API_KEY:-none}"
all="$*"; m=; save() { git add -A; git commit -q --allow-empty -m "$1"; }; while [ $# -gt 0 ]; do [ "$1" = -m ] && m=$2; shift; done; case "$m" in good) echo done > new; git add new; git commit -qm new;; lazy) :;;
 stray) if [[ "$all" == *"not finished"* ]]; then save late; else echo s > stray; fi;;
 wrong) if [[ "$all" == *"check failed"* ]]; then echo right > val; else echo wrong > val; fi; save v;;
 forgets) echo right > val;;
 never) echo wrong > val; save v;; crash) echo junk > junk; echo b > a; exit 7;; hang) echo half > junk; sleep 60;;
 limit) trap '' TERM; echo half > junk; echo 'timestamp=x level=ERROR message="stream error" error="Free usage limit reached. Free models"' >&2; for i in $(seq 60); do sleep 1; done;; esac
X
printf '#!/bin/bash\nif [ -e "'$T'/busy" ]; then rm "'$T'/busy"; echo part > part; echo "dsh: RATE_LIMIT: 429: {}"; exit 1; fi\necho "dsh key=${FREELLMAPI_API_KEY:-none}"; [ "$2" = --add-dir ] && [ -d "$3/objects" ] && echo "git dir given"; echo d > fromdsh; git add -A; git commit -qm d\n' > "$T/dsh"; chmod +x "$T/oc" "$T/dsh"
go() { printf '%s\n' "$@" > "$T/routes"; HOME=$T/home FREELLMAPI_API_KEY=secret CODER_ROUTES=$T/routes CODER_OPENCODE=$T/oc CODER_DSH=$T/dsh CODER_SECONDS=${SECS:-600} CODER_POLL=1 CODER_PAUSE=2 CODER_QUIET=4 bash "$C" 2>&1; }
fresh; out=$(go "# comment" "opencode good 60" "opencode crash 60"); ok "first good model wins" "$?/$(ls | tr '\n' ' ')" "0/a new "
ok "OpenCode never sees the gateway key" "$(grep -c 'key=none' <<<"$out")/$(grep -c secret <<<"$out")" "1/0"
fresh; out=$(go "opencode crash 60" "opencode lazy 60" "dsh auto:coding 60"); ok "crash and no-change fall through to the harness" "$?/$(cat a)/$(ls | tr '\n' ' ')" "0/a/a fromdsh "
ok "the harness gets its key and the git data folder" "$(grep -c 'dsh key=secret' <<<"$out")/$(grep -c 'git dir given' <<<"$out")" "1/1"
fresh; go "opencode crash 60" "opencode lazy 60" > /dev/null; ok "nobody finishes: non-zero exit" "$([ $? -ne 0 ] && echo bad)" "bad"
fresh; SECS=30; out=$(go "opencode good 60"); ok "no time left: nothing is started" "$?/$(grep -c trying <<<"$out")" "1/0"; SECS=600
fresh; t=$(date +%s); out=$(go "opencode limit 60" "opencode good 60" "dsh auto:coding 60"); ok "used-up allowance: other free models are skipped, the harness starts clean" "$?/$(grep -c skipping <<<"$out")/$(ls | tr '\n' ' ')/$([ $(( $(date +%s) - t )) -lt 15 ] && echo quick)" "0/1/a fromdsh /quick"
ok "log noise is not shown" "$(grep -c 'level=ERROR' <<<"$out")" "0"
fresh; t=$(date +%s); out=$(go "opencode hang 60" "opencode good 60"); ok "a silent model is stopped and replaced" "$?/$(ls | tr '\n' ' ')/$([ $(( $(date +%s) - t )) -lt 25 ] && echo quick)" "0/a new /quick"
fresh; out=$(go "opencode stray 60"); ok "uncommitted work: asked once more, then accepted" "$?/$(git log --format=%s -1)/$(grep -c 'not finished: there are uncommitted' <<<"$out")" "0/late/1"
printf 'do it\nVERIFY: grep -q right val\n' > "$T/home/prompt.txt"
fresh; out=$(go "opencode wrong 60"); ok "failed check: the model sees why and fixes it" "$?/$(cat val)/$(grep -c 'check passed' <<<"$out")" "0/right/1"
fresh; out=$(go "opencode forgets 60"); ok "good work that was not committed is committed when the check passes" "$?/$(git log --format=%s -1 | cut -c1-21)/$(git status --porcelain | wc -l | tr -d ' ')" "0/Work by forgets, comm/0"
fresh; out=$(go "opencode never 60"); ok "a check that never passes is not called done" "$([ $? -ne 0 ] && echo bad)/$(grep -c 'finished by' <<<"$out")" "bad/0"
echo "do it" > "$T/home/prompt.txt"; touch "$T/busy"
fresh; out=$(go "dsh auto:coding 60"); ok "per-minute limit: waits, keeps the work and finishes" "$?/$(ls | tr '\n' ' ')/$(grep -c 'carrying on' <<<"$out")" "0/a fromdsh part /1"
cd /; rm -r "$T"; echo "$fails failed"; [ "$fails" = 0 ]
