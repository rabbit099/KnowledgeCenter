#!/usr/bin/env bash
# Update test (make update-test, CI; Phase 6 stage C, ADR-043), synthetic data only:
#   1. images of the current code (as make smoke) and of the previous release, built from a git
#      worktree of its tag (UPDATE_TEST_FROM, default the newest tag before HEAD);
#      UPDATE_TEST_SKIP_BUILD=1 reuses them
#   2. a project on the previous release, seeded by the PREVIOUS code (tests/ops/restore_check.py
#      seed + snapshot run with the old source tree)
#   3. update.sh refusals: no fresh backup (13), another operation holds the lock (5); dry run
#   4. update.sh --backup to the current images, with a probe of the login page through the proxy
#      every half second (unavailability); compare: data, searches of three roles, versions,
#      previews unchanged; again for the same version: nothing to do
#   5. rollback.sh (dry run, real) -> compare with the old code; update.sh again -> compare
# Everything is removed at the end; UPDATE_TEST_KEEP=1 keeps a passing run.
set -euo pipefail
cd "$(dirname "$0")/.."

# The previous release: the newest tag before this commit (on a release tag: the one before it).
FROM_TAG="${UPDATE_TEST_FROM:-$(git describe --tags --abbrev=0 --match 'v[0-9]*' HEAD^ 2>/dev/null || true)}"
[ -n "$FROM_TAG" ] || { echo "No earlier release tag found (git fetch --tags, or set UPDATE_TEST_FROM=vX.Y.Z)."; exit 1; }
OLD="${FROM_TAG#v}"
PREFIX="${SMOKE_IMAGE_PREFIX:-local/baza-wiedzy}"
NEW="${SMOKE_VERSION:-smoke}"
PROJECT="baza-wiedzy-ut"
TEST_IMAGE="baza-wiedzy-worker:test"
STARTED="$(date +%s)"
step() { echo "==> [$(( $(date +%s) - STARTED )) s] $*"; }
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }
for tool in age age-keygen flock git curl; do
    command -v "$tool" >/dev/null 2>&1 || { echo "$tool is not installed (Debian/Ubuntu: apt-get install age util-linux git curl)."; exit 1; }
done
git rev-parse -q --verify "refs/tags/$FROM_TAG" >/dev/null || { echo "git tag $FROM_TAG not found (git fetch --tags)."; exit 1; }

# make perf-update writes a backup of several GB: give UPDATE_TEST_WORK_DIR on a disk (not tmpfs).
WORK="$(mktemp -d -p "${UPDATE_TEST_WORK_DIR:-/tmp}" bw-update-test.XXXXXX)"
case "$WORK" in */bw-update-test.*) ;; *) echo "unexpected work directory"; exit 1 ;; esac
mkdir "$WORK/state" && chmod 777 "$WORK/state"  # the checker runs as uid 10001; synthetic data
git worktree add -q --detach "$WORK/old" "$FROM_TAG"
build() {  # build <source dir> <version>
    docker build --platform linux/amd64 -q -t "$PREFIX-app:$2" -f "$1/docker/app/Dockerfile" "$1" >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-worker:$2" -f "$1/docker/worker/Dockerfile" "$1" >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-db:$2" "$1/docker/db" >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-proxy:$2" "$1/docker/caddy" >/dev/null
}
if [ "${UPDATE_TEST_SKIP_BUILD:-0}" != 1 ]; then
    step "Building images: current code ($NEW), $FROM_TAG ($OLD), test image"
    build . "$NEW"
    build "$WORK/old" "$OLD"
    docker build -q --target test -t "$TEST_IMAGE" -f docker/worker/Dockerfile . >/dev/null
fi

# The env file: every variable of .env.example (update.sh checks the names), synthetic values.
ENV="$WORK/ut.env"
cp .env.example "$ENV"
setv() { awk -v n="$1" -v v="$2" 'index($0, n "=") == 1 { print n "=" v; next } { print }' "$ENV" > "$ENV.tmp" && mv "$ENV.tmp" "$ENV"; }
setv APP_NAME "Baza Wiedzy (update test)"; setv APP_VERSION "$OLD"; setv IMAGE_PREFIX "$PREFIX"
setv TLS_MODE internal; setv PUBLIC_HOSTNAME localhost; setv HTTP_PORT 18680; setv HTTPS_PORT 19043
setv DOCKER_SUBNET 172.30.101.0/24; setv BACKEND_SUBNET 172.30.103.0/24; setv PROXY_IP 172.30.101.10
for s in SECRET_KEY POSTGRES_PASSWORD APP_DB_PASSWORD REDIS_PASSWORD; do setv "$s" "$(secret)"; done
setv POSTGRES_MAX_CONNECTIONS 20
printf 'DB_MEMORY_LIMIT=1g\nBACKUP_DIR=%s\nBACKUP_AGE_RECIPIENTS=%s\n' "$WORK/backups" "$WORK/keys/recipients.txt" >> "$ENV"
mkdir -p "$WORK/keys"
age-keygen -o "$WORK/keys/admin.key" 2>/dev/null
age-keygen -o "$WORK/keys/spare.key" 2>/dev/null
{ age-keygen -y "$WORK/keys/admin.key"; age-keygen -y "$WORK/keys/spare.key"; } > "$WORK/keys/recipients.txt"
env_of() { awk -v n="$2" 'index($0, n "=") == 1 { print substr($0, length(n) + 2) }' "$1"; }
old_compose() { docker compose -p "$PROJECT" --project-directory "$PWD" -f "$WORK/old/docker-compose.yml" --env-file "$ENV" "$@"; }
cur_compose() { docker compose -p "$PROJECT" -f docker-compose.yml --env-file "$ENV" "$@"; }
export UPDATE_LOG="$WORK/logs/update.log" BW_LOCK_DIR="$WORK"
# The target is the working tree (tag "smoke"), not a release checkout: the release-files check
# (exit 18) is covered by tests/ops/test_update_cli.py.
export UPDATE_ALLOW_UNRELEASED=1

# shellcheck disable=SC2317,SC2329  # invoked through trap
cleanup() {
    status=$?
    [ -z "${PROBE_PID:-}" ] || kill "$PROBE_PID" 2>/dev/null || true
    if [ "$status" -ne 0 ]; then
        echo "==> FAILED; state and logs:"
        cur_compose ps -a || true
        cur_compose logs --no-color --tail 30 app worker || true
        [ ! -f "$UPDATE_LOG" ] || tail -n 20 "$UPDATE_LOG"
    fi
    if [ "${UPDATE_TEST_KEEP:-0}" = 1 ] && [ "$status" -eq 0 ]; then
        echo "==> UPDATE_TEST_KEEP=1: project $PROJECT keeps running; work directory $WORK"
        exit 0
    fi
    cur_compose down -v --remove-orphans >/dev/null 2>&1 || true
    git worktree remove --force "$WORK/old" >/dev/null 2>&1 || true
    # Directories Docker created as root (a bind mount of a missing path) need root to go.
    rm -rf "$WORK" 2>/dev/null || docker run --rm -v "$WORK:/w" "$TEST_IMAGE" rm -rf /w/logs /w/old >/dev/null 2>&1 || true
    rm -rf "$WORK" 2>/dev/null || true
    git worktree prune
    exit "$status"
}
trap cleanup EXIT

UV_NEW=(-v baza-wiedzy-test_venv:/venv -v baza-wiedzy-test_uv-cache:/uv-cache)
UV_OLD=(-v baza-wiedzy-ut_venv-old:/venv -v baza-wiedzy-test_uv-cache:/uv-cache)
sync_venv() {  # sync_venv <volumes...> -- <source dir>
    local vols=()
    while [ "$1" != "--" ]; do vols+=("$1"); shift; done
    docker run --rm "${vols[@]}" -v "$2:/src:ro" -w /src -e UV_PROJECT_ENVIRONMENT=/venv \
        -e UV_CACHE_DIR=/uv-cache -e UV_LINK_MODE=copy "$TEST_IMAGE" uv sync --frozen --all-extras --quiet
}
sync_venv "${UV_NEW[@]}" -- "$PWD"
sync_venv "${UV_OLD[@]}" -- "$WORK/old"
checker() {  # checker old|new <mode>: the old code runs with the old source tree and venv
    local code=(-v "$PWD:/src:ro" -e PYTHONPATH=/src/tests) vols=("${UV_NEW[@]}")
    if [ "$1" = old ]; then
        code=(-v "$WORK/old:/old:ro" -v "$PWD/tests:/src/tests:ro" -e PYTHONPATH=/old/src:/src/tests)
        vols=("${UV_OLD[@]}")
    fi
    docker run --rm --network "${PROJECT}_backend" "${vols[@]}" "${code[@]}" -v "$WORK/state:/work" \
        -v "${PROJECT}_storage:/data/storage" -w /tmp \
        -e DATABASE_URL="postgresql+psycopg://baza_wiedzy:$(env_of "$ENV" APP_DB_PASSWORD)@db:5432/baza_wiedzy" \
        -e REDIS_URL="redis://:$(env_of "$ENV" REDIS_PASSWORD)@redis:6379/0" \
        -e SECRET_KEY="$(env_of "$ENV" SECRET_KEY)" -e STORAGE_DIR=/data/storage \
        -e SESSION_COOKIE_SECURE=false -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
        "$TEST_IMAGE" setpriv --reuid=10001 --regid=10001 --clear-groups \
        /venv/bin/python /src/tests/ops/restore_check.py "$2"
}
expect() {  # expect <label> <exit code> <command...>
    local label="$1" wanted="$2" got=0
    shift 2
    "$@" > "$WORK/out.log" 2>&1 || got=$?
    if [ "$got" != "$wanted" ]; then
        echo "FAILED: $label: exit $got, expected $wanted"; tail -n 15 "$WORK/out.log"; exit 1
    fi
    echo "    $label: exit $got"
}
version_in_env() { env_of "$ENV" APP_VERSION; }

step "Release $OLD: start, migrate, seed with the $OLD code"
old_compose up -d --wait --wait-timeout 180 db redis >/dev/null
old_compose run --rm --no-deps app baza-wiedzy migrate >/dev/null
old_compose up -d --wait --wait-timeout 180 >/dev/null
checker old seed
checker old snapshot

timed_update() {  # timed_update <label> <command...>: prints the time and the login page outage
    probe > "$WORK/probe.log" &
    PROBE_PID=$!
    local t0
    t0="$(date +%s)"
    expect "$1" 0 "${@:2}"
    local took=$(( $(date +%s) - t0 ))
    sleep 2
    kill "$PROBE_PID"; PROBE_PID=""
    local down
    down="$(awk '$2 == "down" { if (!f) f = $1; l = $1 } END { if (f) printf "%.1f", l - f + 0.5; else print 0 }' "$WORK/probe.log")"
    local ready
    ready="$(sed -n 's/.*unavailable for about \([0-9]*\) s.*/\1/p; s/.*on the newer schema (unavailable about \([0-9]*\) s).*/\1/p' "$WORK/out.log" | tail -n 1)"
    echo "    $1: $took s; login page through the proxy unavailable $down s; until /ready 5 x ok ${ready:-?} s"
}
probe() {
    while :; do
        if curl -ks -o /dev/null -w '%{http_code}' --max-time 2 "https://localhost:$(env_of "$ENV" HTTPS_PORT)/login" 2>/dev/null | awk '{ exit ($0 == "200") ? 0 : 1 }'; then
            echo "$(date +%s.%N) up"
        else
            echo "$(date +%s.%N) down"
        fi
        sleep 0.5
    done
}

if [ "${UPDATE_TEST_DOCS:-0}" -gt 0 ]; then
    # Measurement only (make perf-update): the synthetic corpus of make perf written by the
    # CURRENT code into the database of the previous release (valid while both have the same
    # schema: schema-compare must say "same"), then update, rollback and update again, timed.
    step "Measurement: $UPDATE_TEST_DOCS synthetic documents (make perf corpus, files of random bytes)"
    docker run --rm --network "${PROJECT}_backend" "${UV_NEW[@]}" -v "$PWD:/src:ro" -v "$WORK/state:/work" \
        -v "${PROJECT}_storage:/data/storage" -w /src \
        -e DATABASE_URL="postgresql+psycopg://baza_wiedzy:$(env_of "$ENV" APP_DB_PASSWORD)@db:5432/baza_wiedzy" \
        -e REDIS_URL="redis://:$(env_of "$ENV" REDIS_PASSWORD)@redis:6379/0" \
        -e SECRET_KEY="$(env_of "$ENV" SECRET_KEY)" -e STORAGE_DIR=/data/storage \
        -e PYTHONPATH=/src/src -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
        "$TEST_IMAGE" setpriv --reuid=10001 --regid=10001 --clear-groups \
        /venv/bin/python /src/scripts/perf_backup.py generate --docs "$UPDATE_TEST_DOCS" --file-kb "${PERF_FILE_KB:-150}"
    timed_update "update $OLD -> $NEW with --backup" ./scripts/update.sh "$NEW" --backup --env-file "$ENV" --project "$PROJECT"
    timed_update "rollback $NEW -> $OLD" ./scripts/rollback.sh --env-file "$ENV" --project "$PROJECT"
    timed_update "update $OLD -> $NEW (fresh backup)" ./scripts/update.sh "$NEW" --env-file "$ENV" --project "$PROJECT"
    step "Measurement done (whole run $(( $(date +%s) - STARTED )) s)"
    exit 0
fi

step "update.sh: refusals and dry run"
expect "without a fresh backup" 13 ./scripts/update.sh "$NEW" --env-file "$ENV" --project "$PROJECT"
( exec 8>>"$WORK/baza-wiedzy-ops-$PROJECT.lock"; flock 8; sleep 20 ) &
sleep 1
expect "while a backup, restore or update runs (lock held)" 5 ./scripts/update.sh "$NEW" --backup --env-file "$ENV" --project "$PROJECT"
wait
expect "dry run with --backup" 0 ./scripts/update.sh "$NEW" --backup --dry-run --env-file "$ENV" --project "$PROJECT"
[ "$(version_in_env)" = "$OLD" ] || { echo "FAILED: the dry run changed APP_VERSION"; exit 1; }
[ ! -d "$WORK/backups" ] || { echo "FAILED: the dry run made a backup"; exit 1; }

step "update.sh $OLD -> $NEW with --backup (probing the login page through the proxy)"
UPDATE_STARTED="$(date +%s)"
timed_update "update with a backup first" ./scripts/update.sh "$NEW" --backup --env-file "$ENV" --project "$PROJECT"
UPDATE_SECONDS=$(( $(date +%s) - UPDATE_STARTED ))
DOWN="$(awk '$2 == "down" { if (!f) f = $1; l = $1 } END { if (f) printf "%.1f", l - f + 0.5; else print 0 }' "$WORK/probe.log")"
grep "updated $OLD -> $NEW" "$WORK/out.log" >/dev/null || { echo "FAILED: no success line"; exit 1; }
[ "$(version_in_env)" = "$NEW" ] || { echo "FAILED: APP_VERSION is not $NEW"; exit 1; }
[ -n "$(find "$WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*')" ] || { echo "FAILED: --backup made no backup"; exit 1; }
checker new compare
expect "the same version again: nothing to do" 0 ./scripts/update.sh "$NEW" --env-file "$ENV" --project "$PROJECT"
grep "nothing to do" "$WORK/out.log" >/dev/null || { echo "FAILED: the second run did something"; exit 1; }

step "rollback.sh to $OLD and update.sh again"
expect "rollback dry run" 0 ./scripts/rollback.sh --dry-run --env-file "$ENV" --project "$PROJECT"
[ "$(version_in_env)" = "$NEW" ] || { echo "FAILED: the dry run changed APP_VERSION"; exit 1; }
timed_update "rollback to the previous release (logs/update.previous)" ./scripts/rollback.sh --env-file "$ENV" --project "$PROJECT"
[ "$(version_in_env)" = "$OLD" ] || { echo "FAILED: APP_VERSION is not $OLD after the rollback"; exit 1; }
# Relative paths of the kept Compose file of $OLD are the installation's (TLS and LDAP files).
[ ! -e "$WORK/logs/releases/$OLD/secrets" ] || { echo "FAILED: the rollback mounted secrets/ next to the kept Compose file"; exit 1; }
docker inspect -f '{{range .Mounts}}{{.Source}} {{end}}' "$(cur_compose ps -q proxy)" | tr ' ' '\n' \
    | awk -v want="$PWD/secrets/tls" '$0 == want { f = 1 } END { exit !f }' \
    || { echo "FAILED: after the rollback the proxy does not mount secrets/tls of the installation"; exit 1; }
checker old compare
timed_update "update again (the backup is still fresh)" ./scripts/update.sh "$NEW" --env-file "$ENV" --project "$PROJECT"
checker new compare

step "logs/update.log: no secrets"
for s in SECRET_KEY POSTGRES_PASSWORD APP_DB_PASSWORD REDIS_PASSWORD; do
    if grep -F -- "$(env_of "$ENV" "$s")" "$UPDATE_LOG" >/dev/null; then echo "FAILED: $s in update.log"; exit 1; fi
done
echo "    $(wc -l < "$UPDATE_LOG") lines, no secret values:"
sed 's/^/      /' "$UPDATE_LOG"
step "Update test passed: update $OLD -> $NEW took $UPDATE_SECONDS s (with the backup), login page unavailable about $DOWN s; whole test $(( $(date +%s) - STARTED )) s"
