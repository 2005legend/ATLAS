#!/bin/bash
# Deterministic fixture repository for the M2 bridge tests.
# Usage: fixture_repo.sh <target-dir>   -> creates <target-dir>/fixture.git (bare)
#   tag v1  = C1: README.md, src/app.py, old_name.txt (renameable), to_delete.txt, assets/logo.bin (binary)
#   feature = C2: C1 + src/app.py changed
#   main    = C3: C2 + to_delete.txt removed + docs/notes.md added
# Fixed author, committer and dates, so commit SHAs are identical on every run and machine.
set -euo pipefail
target="${1:?usage: fixture_repo.sh <target-dir>}"
mkdir -p "$target"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

export GIT_AUTHOR_NAME="ATLAS fixture" GIT_AUTHOR_EMAIL="fixture@atlas.local"
export GIT_COMMITTER_NAME="ATLAS fixture" GIT_COMMITTER_EMAIL="fixture@atlas.local"
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
g() { git -C "$work" -c init.defaultBranch=main -c commit.gpgsign=false -c core.autocrlf=false "$@"; }
at() { export GIT_AUTHOR_DATE="$1 +0000" GIT_COMMITTER_DATE="$1 +0000"; }

g init -q
mkdir -p "$work/src" "$work/assets"
printf '# Fixture\n' > "$work/README.md"
printf 'def greet():\n    return "hello"\n' > "$work/src/app.py"
printf 'rename me\n' > "$work/old_name.txt"
printf 'delete me\n' > "$work/to_delete.txt"
printf '\x89PNG\r\n\x1a\n\x00\x01\x02\x03fixture\x00\xff' > "$work/assets/logo.bin"
g add -A
at "2026-01-01T00:00:00"; g commit -q -m "C1 initial"
g tag v1

printf 'def greet():\n    return "hello, world"\n' > "$work/src/app.py"
g add -A
at "2026-01-02T00:00:00"; g commit -q -m "C2 change greeting"
g branch feature

g rm -q to_delete.txt
mkdir -p "$work/docs"; printf 'notes\n' > "$work/docs/notes.md"
g add -A
at "2026-01-03T00:00:00"; g commit -q -m "C3 remove file, add notes"

rm -rf "$target/fixture.git"
git clone -q --bare "$work" "$target/fixture.git"
git --git-dir="$target/fixture.git" config gc.auto 0
echo "$target/fixture.git"
