#!/usr/bin/env bash
# `make test` of a commit in a clean git worktree (make test-clean): no .env, no logs/, no other
# ignored or untracked file of this directory, as in CI. Run it before every push: a test that
# passes only here because of a local file fails in CI.
#
#   scripts/test_clean.sh [<commit>]     default HEAD (uncommitted changes are NOT tested)
#
# The worktree is in a temporary directory with its own .venv (from uv's cache) and is removed
# at the end. Exit codes: 0 passed and nothing written into the worktree, 1 otherwise, 2 usage.
set -euo pipefail
cd "$(dirname "$0")/.."

[ $# -le 1 ] || { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
COMMIT="$(git rev-parse -q --verify "${1:-HEAD}^{commit}")" || { echo "no such commit: ${1:-HEAD}"; exit 2; }
[ -z "$(git status --porcelain)" ] || echo "note: uncommitted changes are not tested, only commit ${COMMIT:0:7}"

WORK="$(mktemp -d)"
# shellcheck disable=SC2317,SC2329  # invoked through trap
cleanup() {
    git worktree remove --force "$WORK/tree" >/dev/null 2>&1 || true
    rm -rf "$WORK"
    git worktree prune
}
trap cleanup EXIT
git worktree add -q --detach "$WORK/tree" "$COMMIT"
echo "==> make test of ${COMMIT:0:7} in a clean worktree"
env -u VIRTUAL_ENV -u UV_PROJECT_ENVIRONMENT make -C "$WORK/tree" test || exit 1

left="$(git -C "$WORK/tree" status --porcelain --ignored | awk '!/(__pycache__|\.venv|\.[a-z_]+_cache)\/$/')"
[ -z "$left" ] || { echo "FAILED: the tests wrote into the repository:"; echo "$left"; exit 1; }
echo "==> clean worktree: passed, nothing written into it"
