#!/usr/bin/env bash
# Restore test (make restore-test, CI; Phase 6 stage B, ADR-041), synthetic data only:
#   1. build the images (as make smoke; RESTORE_TEST_SKIP_BUILD=1 reuses them) and the test image
#   2. SOURCE project: start, migrate, seed through the application (tests/ops/restore_check.py
#      seed: versions, a deleted version, categories, a scan with OCR, PDF previews,
#      duplicates, three roles); stop the workers and leave work that lives only in Redis
#      (inflight); record what the users see (snapshot)
#   3. backup.sh with two generated age keys; add to the archive the file of a deleted version
#      (it must be removed again by the restore)
#   4. restore.sh: dry run; refusals (the running source with data -> 9, a backup of another
#      schema -> 10, the target with data -> 8); the real restore into the TARGET project
#      (other secrets, subnets and ports)
#   5. tests/ops/restore_check.py check on the target: same searches for three roles, versions,
#      categories, previews, audit; the reconciliation (queued work processed, index refreshed,
#      previews rendered again, the deleted file removed again)
#   6. restore_drill.sh (the periodic restore test of stage E) on the source: guard, dry run, a
#      real drill into <source>-drill that is removed afterwards, the source unchanged
#   7. a stack of release 0.6.0 started by hand from a git worktree (no update.sh, no
#      logs/releases/), these newer scripts beside it: backup, drill, the drill again as if the
#      installation had been updated meanwhile, a restore with 0.6.0 and one with the current
#      release (--any-db-image), each compared. 0.6.0 stays fixed here: the only release with
#      backups but without commands for a restore. Drop this step (and OWN_COMMANDS in
#      restore.sh) when no backup of 0.6.0 is kept any more.
# Everything (all projects, volumes, keys, backups) is removed at the end; RESTORE_TEST_KEEP=1
# keeps a passing run for inspection.
set -euo pipefail
cd "$(dirname "$0")/.."

PREFIX="${SMOKE_IMAGE_PREFIX:-local/baza-wiedzy}"
VERSION="${SMOKE_VERSION:-smoke}"
SRC="baza-wiedzy-rt-src"
DST="baza-wiedzy-rt-dst"
PREV="baza-wiedzy-rt-prev"
PREV_VERSION="0.6.0"
PREV_PREFIX="local/baza-wiedzy-rt"  # own names: the images of a real 0.6.0 here are not retagged
TEST_IMAGE="baza-wiedzy-worker:test"
STARTED="$(date +%s)"

for tool in age age-keygen flock sha256sum; do
    command -v "$tool" >/dev/null 2>&1 || { echo "$tool is not installed (Debian/Ubuntu: apt-get install age util-linux)."; exit 1; }
done
git rev-parse -q --verify "refs/tags/v$PREV_VERSION" >/dev/null \
    || { echo "git tag v$PREV_VERSION not found (git fetch --tags)."; exit 1; }
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }
step() { echo "==> [$(( $(date +%s) - STARTED )) s] $*"; }

if [ "${RESTORE_TEST_SKIP_BUILD:-0}" != 1 ]; then
    step "Building images ($PREFIX-*:$VERSION) and the test image"
    docker build --platform linux/amd64 -q -t "$PREFIX-app:$VERSION" -f docker/app/Dockerfile . >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-worker:$VERSION" -f docker/worker/Dockerfile . >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-db:$VERSION" docker/db >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-proxy:$VERSION" docker/caddy >/dev/null
    docker build -q --target test -t "$TEST_IMAGE" -f docker/worker/Dockerfile . >/dev/null
fi

WORK="$(mktemp -d)"
mkdir "$WORK/state"
chmod 777 "$WORK/state"  # the checker runs as the app user (uid 10001); synthetic data only
make_env() {  # make_env <file> <subnet digit> <backend digit> <http port> <https port>
    cat > "$1" <<ENV
APP_NAME=Baza Wiedzy (restore test)
APP_VERSION=$VERSION
IMAGE_PREFIX=$PREFIX
PUBLIC_HOSTNAME=localhost
TLS_MODE=internal
HTTP_PORT=$4
HTTPS_PORT=$5
DOCKER_SUBNET=172.30.$2.0/24
BACKEND_SUBNET=172.30.$3.0/24
PROXY_IP=172.30.$2.10
SECRET_KEY=$(secret)
POSTGRES_PASSWORD=$(secret)
APP_DB_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
DB_MEMORY_LIMIT=1g
POSTGRES_MAX_CONNECTIONS=20
ENV
}
make_env "$WORK/src.env" 81 83 18180 18543
make_env "$WORK/dst.env" 85 87 18280 18643
VERSION="$PREV_VERSION" PREFIX="$PREV_PREFIX" make_env "$WORK/prev.env" 93 95 18480 18843
VERSION="$PREV_VERSION" PREFIX="$PREV_PREFIX" make_env "$WORK/prevdst.env" 85 87 18280 18643
src() { docker compose -p "$SRC" -f docker-compose.yml --env-file "$WORK/src.env" "$@"; }
dst() { docker compose -p "$DST" -f docker-compose.yml --env-file "$WORK/dst.env" "$@"; }
prev() { docker compose -p "$PREV" --project-directory "$PWD" -f "$WORK/old/docker-compose.yml" --env-file "$WORK/prev.env" "$@"; }
env_of() { awk -v n="$2" 'index($0, n "=") == 1 { print substr($0, length(n) + 2) }' "$1"; }

# shellcheck disable=SC2317,SC2329  # invoked through trap
cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "==> FAILED; target state and logs:"
        dst ps -a || true
        dst logs --no-color --tail 30 app worker || true
    fi
    if [ "${RESTORE_TEST_KEEP:-0}" = 1 ] && [ "$status" -eq 0 ]; then
        echo "==> RESTORE_TEST_KEEP=1: both projects keep running; work directory $WORK"
        exit 0
    fi
    src down -v --remove-orphans >/dev/null 2>&1 || true
    dst down -v --remove-orphans >/dev/null 2>&1 || true
    docker compose -p "$SRC-drill" -f docker-compose.yml --env-file "$WORK/src.env" down -v --remove-orphans >/dev/null 2>&1 || true
    for p in "$PREV" "$PREV-drill"; do
        docker compose -p "$p" -f docker-compose.yml --env-file "$WORK/prev.env" down -v --remove-orphans >/dev/null 2>&1 || true
    done
    for i in app worker db proxy; do
        docker image rm "$PREV_PREFIX-$i:$PREV_VERSION" "$PREV_PREFIX-$i:$VERSION" >/dev/null 2>&1 || true
    done
    git worktree remove --force "$WORK/old" >/dev/null 2>&1 || true
    rm -rf "$WORK"
    git worktree prune
    exit "$status"
}
trap cleanup EXIT

# The checker: the test image on the backend network of one project, its storage volume at
# /data/storage, as the app user (uid 10001, like app and worker), with the project's secrets.
UV_VOLUMES=(-v baza-wiedzy-test_venv:/venv -v baza-wiedzy-test_uv-cache:/uv-cache)
docker run --rm "${UV_VOLUMES[@]}" -v "$PWD:/src:ro" -w /src -e UV_PROJECT_ENVIRONMENT=/venv \
    -e UV_CACHE_DIR=/uv-cache -e UV_LINK_MODE=copy "$TEST_IMAGE" uv sync --frozen --all-extras --quiet
checker() {  # checker <project> <env file> <mode>
    local env="$2"
    docker run --rm --network "$1_backend" "${UV_VOLUMES[@]}" -v "$PWD:/src:ro" -v "$WORK/state:/work" \
        -v "$1_storage:/data/storage" -w /src \
        -e DATABASE_URL="postgresql+psycopg://baza_wiedzy:$(env_of "$env" APP_DB_PASSWORD)@db:5432/baza_wiedzy" \
        -e REDIS_URL="redis://:$(env_of "$env" REDIS_PASSWORD)@redis:6379/0" \
        -e SECRET_KEY="$(env_of "$env" SECRET_KEY)" -e STORAGE_DIR=/data/storage \
        -e SESSION_COOKIE_SECURE=false -e PYTHONPATH=/src/tests -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
        "$TEST_IMAGE" setpriv --reuid=10001 --regid=10001 --clear-groups \
        /venv/bin/python /src/tests/ops/restore_check.py "$3"
}

step "Source project: start, migrate"
src up -d --wait --wait-timeout 180 db redis >/dev/null
src run --rm --no-deps app baza-wiedzy migrate
src up -d --wait --wait-timeout 180 >/dev/null
step "Source: synthetic documents through the application (workers running)"
checker "$SRC" "$WORK/src.env" seed
step "Source: work that lives only in Redis (workers stopped)"
src stop worker ocr-worker >/dev/null
checker "$SRC" "$WORK/src.env" inflight
TOMBSTONE="$(sed -n 's/.*"tombstone": "\([0-9a-f]*\)".*/\1/p' "$WORK/state/state.json")"
step "Source: what the users see"
checker "$SRC" "$WORK/src.env" snapshot

step "Backup of the source"
mkdir -p "$WORK/keys"
age-keygen -o "$WORK/keys/admin.key" 2>/dev/null
age-keygen -o "$WORK/keys/spare.key" 2>/dev/null
{ age-keygen -y "$WORK/keys/admin.key"; age-keygen -y "$WORK/keys/spare.key"; } > "$WORK/keys/recipients.txt"
BACKUP_STARTED="$(date +%s)"
BACKUP_DIR="$WORK/backups" BACKUP_AGE_RECIPIENTS="$WORK/keys/recipients.txt" \
    ./scripts/backup.sh --env-file "$WORK/src.env" --project "$SRC"
BACKUP_SECONDS=$(( $(date +%s) - BACKUP_STARTED ))
B="$(find "$WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*' | sort | tail -n 1)"
# The file of a deleted version inside the archive (as from an older backup or a manual copy).
mkdir -p "$WORK/extra/originals/${TOMBSTONE:0:2}/${TOMBSTONE:2:2}"
printf 'synthetic leftover\n' > "$WORK/extra/originals/${TOMBSTONE:0:2}/${TOMBSTONE:2:2}/$TOMBSTONE"
touch -d '3 days ago' "$WORK/extra/originals/${TOMBSTONE:0:2}/${TOMBSTONE:2:2}/$TOMBSTONE"
age -d -i "$WORK/keys/admin.key" "$B/files.tar.age" > "$WORK/files.tar"
tar -rf "$WORK/files.tar" -C "$WORK/extra" "originals/${TOMBSTONE:0:2}/${TOMBSTONE:2:2}/$TOMBSTONE"
age -R "$WORK/keys/recipients.txt" -o "$B/files.tar.age" "$WORK/files.tar"
rm -f "$WORK/files.tar"
(cd "$B" && sha256sum db.dump.age files.tar.age manifest.json > SHA256SUMS)

restore() { ./scripts/restore.sh "$@"; }
expect() {  # expect <label> <wanted exit code> <command...>
    local label="$1" wanted="$2" got=0
    shift 2
    "$@" > "$WORK/restore.log" 2>&1 || got=$?
    [ "$got" = "$wanted" ] || { echo "FAILED: $label: exit $got, expected $wanted"; cat "$WORK/restore.log"; exit 1; }
    echo "    $label: exit $got"
}
step "restore.sh: dry run and refusals"
expect "dry run into the empty target" 0 restore "$B" --dry-run --env-file "$WORK/dst.env" --project "$DST"
[ -z "$(docker volume ls -q --filter "name=^${DST}_")" ] || { echo "FAILED: the dry run created volumes"; exit 1; }
expect "into the running source with data, even with --force-overwrite" 9 \
    restore "$B" --identity "$WORK/keys/spare.key" --env-file "$WORK/src.env" --project "$SRC" --force-overwrite
cp -R "$B" "$WORK/older"
sed -i 's/^  "schema_revisions": \[.*\],$/  "schema_revisions": ["core_0001"],/' "$WORK/older/manifest.json"
(cd "$WORK/older" && sha256sum db.dump.age files.tar.age manifest.json > SHA256SUMS)
expect "a backup of an older schema" 10 restore "$WORK/older" --dry-run --env-file "$WORK/dst.env" --project "$DST"
cp -R "$B" "$WORK/otherdb"
sed -i -e 's/^  "db_image_id": ".*",$/  "db_image_id": "sha256:0000",/' \
       -e 's/^  "db_repo_digest": ".*",$/  "db_repo_digest": "",/' "$WORK/otherdb/manifest.json"
(cd "$WORK/otherdb" && sha256sum db.dump.age files.tar.age manifest.json > SHA256SUMS)
expect "a backup made with another db image" 10 restore "$WORK/otherdb" --dry-run --env-file "$WORK/dst.env" --project "$DST"
expect "... with --any-db-image (dry run)" 0 restore "$WORK/otherdb" --dry-run --any-db-image --env-file "$WORK/dst.env" --project "$DST"
rm "$WORK/older/SHA256SUMS"
expect "a backup without its checksums" 4 restore "$WORK/older" --dry-run --env-file "$WORK/dst.env" --project "$DST"

step "restore.sh into the target project (other secrets, subnets, ports)"
RESTORE_STARTED="$(date +%s)"
restore "$B" --identity "$WORK/keys/spare.key" --env-file "$WORK/dst.env" --project "$DST"
RESTORE_SECONDS=$(( $(date +%s) - RESTORE_STARTED ))
expect "again into the restored target (data)" 9 \
    restore "$B" --identity "$WORK/keys/spare.key" --env-file "$WORK/dst.env" --project "$DST"
dst stop app worker ocr-worker proxy >/dev/null
expect "into the stopped target with data, without --force-overwrite" 8 \
    restore "$B" --dry-run --env-file "$WORK/dst.env" --project "$DST"
# On purpose over the stopped target (its data replaced); the check below runs on this result.
expect "into the stopped target with --force-overwrite" 0 \
    restore "$B" --identity "$WORK/keys/admin.key" --env-file "$WORK/dst.env" --project "$DST" --force-overwrite
grep "removing the database, files and queue" "$WORK/restore.log" >/dev/null \
    || { echo "FAILED: --force-overwrite did not remove the old data"; exit 1; }

step "Target: compare with the source, reconciliation"
checker "$DST" "$WORK/dst.env" check

step "restore_drill.sh: the newest backup of the source into $SRC-drill (the periodic restore test)"
dst down -v --remove-orphans >/dev/null 2>&1  # memory for the drill; the target is checked
drill() {
    BACKUP_DIR="$WORK/backups" RESTORE_DRILL_IDENTITY="$WORK/keys/spare.key" RESTORE_DRILL_STATUS="$WORK/drill.json" \
        RESTORE_DRILL_PROJECT="${DRILL_NAME:-}" RESTORE_DRILL_HTTP_PORT=18380 RESTORE_DRILL_HTTPS_PORT=18743 \
        RESTORE_DRILL_DOCKER_SUBNET=172.30.89.0/24 RESTORE_DRILL_BACKEND_SUBNET=172.30.91.0/24 \
        RESTORE_DRILL_PROXY_IP=172.30.89.10 ./scripts/restore_drill.sh --env-file "$WORK/src.env" --project "$SRC" "$@"
}
drill_left() { { docker ps -aq --filter "label=com.docker.compose.project=$SRC-drill"; docker volume ls -q --filter "label=com.docker.compose.project=$SRC-drill"; } | awk 'END { print NR }'; }
DRILL_NAME="$SRC" expect "a drill project named like the installation" 2 drill
DRILL_NAME="$SRC-copy" expect "a drill project not named <name>-drill" 2 drill
expect "drill dry run" 0 drill --dry-run
[ "$(drill_left)" = 0 ] || { echo "FAILED: the drill dry run created containers or volumes"; exit 1; }
# shellcheck disable=SC2016  # $APP_DB_NAME is expanded inside the db container
src_versions() { src exec -T db sh -c 'psql -X -t -A -U postgres -d "$APP_DB_NAME" -c "SELECT count(*) FROM doc_versions"'; }
SRC_DOCS="$(src_versions)"
DRILL_STARTED="$(date +%s)"
expect "drill" 0 drill
DRILL_SECONDS=$(( $(date +%s) - DRILL_STARTED ))
[ "$(drill_left)" = 0 ] || { echo "FAILED: the drill left containers or volumes of $SRC-drill"; exit 1; }
grep '"last_exit_code": 0,' "$WORK/drill.json" >/dev/null || { echo "FAILED: restore-drill status"; cat "$WORK/drill.json"; exit 1; }
[ "$(src_versions)" = "$SRC_DOCS" ] \
    || { echo "FAILED: the drill changed the source"; exit 1; }
src ps --status running --services | awk '$0 == "app" { f = 1 } END { exit !f }' || { echo "FAILED: the source app stopped"; exit 1; }
echo "    drill: restored and removed in $DRILL_SECONDS s; source unchanged"

step "Release $PREV_VERSION started by hand from a worktree, scripts of this commit: build, start, seed"
src down -v --remove-orphans >/dev/null 2>&1
git worktree add -q --detach "$WORK/old" "v$PREV_VERSION"
for i in app worker db proxy; do
    case "$i" in app|worker) f="$WORK/old/docker/$i/Dockerfile"; c="$WORK/old" ;; db) c="$WORK/old/docker/db"; f="$c/Dockerfile" ;; *) c="$WORK/old/docker/caddy"; f="$c/Dockerfile" ;; esac
    docker build --platform linux/amd64 -q -t "$PREV_PREFIX-$i:$PREV_VERSION" -f "$f" "$c" >/dev/null
    docker tag "$PREFIX-$i:$VERSION" "$PREV_PREFIX-$i:$VERSION"
done
OLD_VENV=(-v baza-wiedzy-ut_venv-old:/venv -v baza-wiedzy-test_uv-cache:/uv-cache)
docker run --rm "${OLD_VENV[@]}" -v "$WORK/old:/src:ro" -w /src -e UV_PROJECT_ENVIRONMENT=/venv \
    -e UV_CACHE_DIR=/uv-cache -e UV_LINK_MODE=copy "$TEST_IMAGE" uv sync --frozen --all-extras --quiet
old_checker() {  # as checker, with the application code of the old release
    docker run --rm --network "$1_backend" "${OLD_VENV[@]}" -v "$WORK/old:/old:ro" -v "$PWD/tests:/src/tests:ro" \
        -v "$WORK/state:/work" -v "$1_storage:/data/storage" -w /tmp \
        -e DATABASE_URL="postgresql+psycopg://baza_wiedzy:$(env_of "$2" APP_DB_PASSWORD)@db:5432/baza_wiedzy" \
        -e REDIS_URL="redis://:$(env_of "$2" REDIS_PASSWORD)@redis:6379/0" \
        -e SECRET_KEY="$(env_of "$2" SECRET_KEY)" -e STORAGE_DIR=/data/storage \
        -e SESSION_COOKIE_SECURE=false -e PYTHONPATH=/old/src:/src/tests -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
        "$TEST_IMAGE" setpriv --reuid=10001 --regid=10001 --clear-groups \
        /venv/bin/python /src/tests/ops/restore_check.py "$3"
}
prev up -d --wait --wait-timeout 180 db redis >/dev/null
prev run --rm --no-deps app baza-wiedzy migrate >/dev/null
prev up -d --wait --wait-timeout 180 >/dev/null
old_checker "$PREV" "$WORK/prev.env" seed
prev stop worker ocr-worker >/dev/null
old_checker "$PREV" "$WORK/prev.env" inflight
old_checker "$PREV" "$WORK/prev.env" snapshot
expect "backup of release $PREV_VERSION with these scripts" 0 env BACKUP_DIR="$WORK/prevbackups" \
    BACKUP_AGE_RECIPIENTS="$WORK/keys/recipients.txt" ./scripts/backup.sh --env-file "$WORK/prev.env" --project "$PREV"
PB="$(find "$WORK/prevbackups" -mindepth 1 -maxdepth 1 -type d -name '2*')"
log_has() { grep -F "$1" "$WORK/restore.log" >/dev/null || { echo "FAILED: the output lacks: $1"; cat "$WORK/restore.log"; exit 1; }; }
prev_drill() {  # prev_drill <env file>
    BACKUP_DIR="$WORK/prevbackups" RESTORE_DRILL_IDENTITY="$WORK/keys/spare.key" RESTORE_DRILL_STATUS="$WORK/prevdrill.json" \
        RESTORE_DRILL_HTTP_PORT=18380 RESTORE_DRILL_HTTPS_PORT=18743 RESTORE_DRILL_DOCKER_SUBNET=172.30.89.0/24 \
        RESTORE_DRILL_BACKEND_SUBNET=172.30.91.0/24 RESTORE_DRILL_PROXY_IP=172.30.89.10 \
        ./scripts/restore_drill.sh --env-file "$1" --project "$PREV"
}
step "Release $PREV_VERSION: drill, then the same backup after the installation was updated"
expect "drill of the $PREV_VERSION installation" 0 prev_drill "$WORK/prev.env"
log_has "release $PREV_VERSION has no commands for a restore"
sed "s/^APP_VERSION=.*/APP_VERSION=$VERSION/" "$WORK/prev.env" > "$WORK/prevupdated.env"
expect "drill when the installation runs a newer release than the newest backup" 0 prev_drill "$WORK/prevupdated.env"
log_has "the drill runs $PREV_VERSION"
[ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PREV-drill")" ] || { echo "FAILED: the drill left containers"; exit 1; }
prev down -v --remove-orphans >/dev/null 2>&1

step "Release $PREV_VERSION: restore.sh with the release of the backup, compare"
expect "restore with release $PREV_VERSION" 0 \
    restore "$PB" --identity "$WORK/keys/admin.key" --env-file "$WORK/prevdst.env" --project "$DST"
old_checker "$DST" "$WORK/prevdst.env" check
docker compose -p "$DST" -f docker-compose.yml --env-file "$WORK/prevdst.env" down -v --remove-orphans >/dev/null 2>&1
step "Release $PREV_VERSION: the same backup into the current release (--any-db-image), compare"
expect "restore with the current release" 0 \
    restore "$PB" --identity "$WORK/keys/admin.key" --env-file "$WORK/dst.env" --project "$DST" --any-db-image
checker "$DST" "$WORK/dst.env" check

step "Restore test passed: backup ${BACKUP_SECONDS} s, restore ${RESTORE_SECONDS} s, drill ${DRILL_SECONDS} s, whole test $(( $(date +%s) - STARTED )) s"
