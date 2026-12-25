#!/bin/bash
# The launcher with stand-in engines: order, fallback, clean retry, no key leak. No root, no network.
set -u
C=$(cd "$(dirname "$0")/.." && pwd)/coder; T=$(mktemp -d); fails=0
ok() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1: expected [$3], got [$2]"; fails=$((fails+1)); fi; }
fresh() { rm -r "$T/w" 2>/dev/null; git init -q "$T/w"; cd "$T/w"; git config user.name t; git config user.email t@t; echo a > a; git add a; git commit -qm a; }
mkdir -p "$T/home"; echo "do it" > "$T/home/prompt.txt"
cat > "$T/oc" <<'X'
#!/bin/bash
echo "key=${FREELLMAPI_API_KEY:-none}"
for m; do :; done; while [ $# -gt 0 ]; do [ "$1" = -m ] && m=$2; shift; done; case "$m" in good) echo done > new; git add new; git commit -qm new;; lazy) :;; crash) echo junk > junk; echo b > a; exit 7;; hang) echo half > junk; sleep 60;;
 limit) echo half > junk; echo 'timestamp=x level=ERROR message="stream error" error="Free usage limit reached. Free models"' >&2; sleep 60;; esac
X
printf '#!/bin/bash\necho "dsh key=${FREELLMAPI_API_KEY:-none}"; echo d > fromdsh\n' > "$T/dsh"; chmod +x "$T/oc" "$T/dsh"
go() { printf '%s\n' "$@" > "$T/routes"; HOME=$T/home FREELLMAPI_API_KEY=secret CODER_ROUTES=$T/routes CODER_OPENCODE=$T/oc CODER_DSH=$T/dsh CODER_SECONDS=${SECS:-600} CODER_POLL=1 CODER_QUIET=4 bash "$C" 2>&1; }
fresh; out=$(go "# comment" "opencode good 60" "opencode crash 60"); ok "first good model wins" "$?/$(ls | tr '\n' ' ')" "0/a new "
ok "OpenCode never sees the gateway key" "$(grep -c 'key=none' <<<"$out")/$(grep -c secret <<<"$out")" "1/0"
fresh; out=$(go "opencode crash 60" "opencode lazy 60" "dsh auto:coding 60"); ok "crash and no-change fall through to the harness" "$?/$(cat a)/$(ls | tr '\n' ' ')" "0/a/a fromdsh "
ok "the harness does get its key" "$(grep -c 'dsh key=secret' <<<"$out")" "1"
fresh; go "opencode crash 60" "opencode lazy 60" > /dev/null; ok "nobody finishes: non-zero exit, clean tree" "$([ $? -ne 0 ] && echo bad)/$(git status --porcelain | wc -l | tr -d ' ')" "bad/0"
fresh; SECS=30; out=$(go "opencode good 60"); ok "no time left: nothing is started" "$?/$(grep -c trying <<<"$out")" "1/0"; SECS=600
fresh; t=$(date +%s); out=$(go "opencode limit 60" "opencode good 60" "dsh auto:coding 60"); ok "used-up allowance: other free models are skipped, the harness starts clean" "$?/$(grep -c skipping <<<"$out")/$(ls | tr '\n' ' ')/$([ $(( $(date +%s) - t )) -lt 15 ] && echo quick)" "0/1/a fromdsh /quick"
ok "log noise is not shown" "$(grep -c 'level=ERROR' <<<"$out")" "0"
fresh; t=$(date +%s); out=$(go "opencode hang 60" "opencode good 60"); ok "a silent model is stopped and replaced" "$?/$(ls | tr '\n' ' ')/$([ $(( $(date +%s) - t )) -lt 25 ] && echo quick)" "0/a new /quick"
cd /; rm -r "$T"; echo "$fails failed"; [ "$fails" = 0 ]
