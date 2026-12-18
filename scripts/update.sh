#!/usr/bin/env bash
# Update a running installation to another release (Phase 6 stage C, ADR-043).
#
#   scripts/update.sh <version> [--backup] [--dry-run] [options]
#
# Run it from the files of the TARGET release: a git checkout at tag v<version> without local
# changes (other than .env and logs/), or on an offline server the unpacked release files of
# offline_bundle.sh (RELEASE, RELEASE.sha256). Its docker-compose.yml, .env.example and
# scripts/ are used. Options: --backup (make a backup first when the last one is not fresh),
# --env-file <file> (default ./.env), --project <Compose project> (default baza-wiedzy),
# --compose-file <file> (default ./docker-compose.yml), --dry-run (every check, the plan, no
# change; may pull the images of the target, which changes no installation).
#
# Order: checks that change nothing (lock shared with backup/restore/rollback; Docker; .env
# against the release's .env.example, by NAME only; docker compose config; the installation
# runs; free disk; the images of the target pulled or loaded BEFORE anything stops; the schema
# is not newer than the target; a backup younger than UPDATE_BACKUP_MAX_AGE_HOURS, or --backup)
# -> stop worker and ocr-worker (users keep working on the old app) -> migrate -> APP_VERSION in
# the env file -> start everything with the new images -> /ready (5 x ok) -> checks after the
# update (login page, search probe, search-check). Running it again for the same version
# repairs an interrupted update and otherwise does nothing.
#
# Settings (environment, or lines in the env file; the environment wins):
# UPDATE_BACKUP_MAX_AGE_HOURS (24), UPDATE_MIN_FREE_MB (3072), UPDATE_READY_TIMEOUT seconds
# (180), SKIP_PULL=1 (offline server: the images must be loaded from the offline bundle);
# environment only: UPDATE_LOG (default logs/update.log of the project directory),
# UPDATE_ALLOW_UNRELEASED=1 (tests and development only: skip the release-files check).
#
# Exit codes: 0 updated (or already at that version), 1 unexpected failure, 2 usage or
# configuration error (also: the installation does not run), 5 a backup, restore, update or
# rollback of the project is running, 6 not enough disk space, 10 the database is newer than
# the target (use rollback.sh), 11 the env file misses variables of the release or the Compose
# file is invalid, 12 images of the target not available, 13 no fresh backup (or the backup
# failed), 14 migration failed (the old version still runs; workers stopped), 15 the new version
# does not become ready (go back with rollback.sh), 16 updated and running, but a check after
# the update failed (see the message), 18 the files are not release <version> (checkout not at
# tag v<version>, local changes, or an offline release tree that differs from its RELEASE.sha256).
#
# Output and logs/update.log: versions, counts, durations; never secrets, file names or titles.
# shellcheck disable=SC2016  # "$..." in single quotes is expanded inside the containers, on purpose
set -Eeuo pipefail
umask 077
trap 'rc=$?; if [[ $- == *e* ]]; then printf "%s ERROR: unexpected failure at line %s (exit %s)\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$LINENO" "$rc" >&2; fi' ERR

PROG="update.sh"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.yml"
PROJECT="baza-wiedzy"
DRY_RUN=0
RUN_BACKUP=0
TARGET=""
LOG_FILE="${UPDATE_LOG:-$PROJECT_DIR/logs/update.log}"

log() {
    local line
    line="$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"
    printf '%s\n' "$line"
    if [ "$DRY_RUN" = 0 ] && [ -n "${LOGGING:-}" ]; then printf '%s %s\n' "$PROG" "$line" >> "$LOG_FILE"; fi
}
die() {  # die <code> <message> [what to do]
    local code="$1"; shift
    log "ERROR: $1" >&2
    [ $# -lt 2 ] || log "  what to do: $2" >&2
    exit "$code"
}
usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

# --- arguments ----------------------------------------------------------------------------
[ $# -gt 0 ] || usage
while [ $# -gt 0 ]; do
    case "$1" in
        --backup) RUN_BACKUP=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --env-file) [ $# -ge 2 ] || die 2 "--env-file needs a file"; ENV_FILE="$2"; shift ;;
        --project) [ $# -ge 2 ] || die 2 "--project needs a name"; PROJECT="$2"; shift ;;
        --compose-file) [ $# -ge 2 ] || die 2 "--compose-file needs a file"; COMPOSE_FILE="$2"; shift ;;
        -h|--help) usage ;;
        -*) die 2 "unknown argument: $1 (see $PROG --help)" ;;
        *) [ -z "$TARGET" ] || die 2 "only one version"; TARGET="$1" ;;
    esac
    shift
done
[ -n "$TARGET" ] || die 2 "give the version to update to, e.g. $PROG 0.7.0"
[[ "$TARGET" =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ ]] || die 2 "not a version: use the release number without v, e.g. 0.7.0"
for tool in docker flock awk df; do
    command -v "$tool" >/dev/null 2>&1 || die 2 "$tool is not installed"
done
[ -r "$ENV_FILE" ] || die 2 "env file not readable (--env-file)"
if [ "$DRY_RUN" = 0 ]; then  # every real run leaves its lines in the log, refusals included
    mkdir -p "$(dirname "$LOG_FILE")"
    LOGGING=1
fi
[ -r "$COMPOSE_FILE" ] || die 2 "Compose file not readable (--compose-file)"
EXAMPLE="$(dirname "$COMPOSE_FILE")/.env.example"
[ -r "$EXAMPLE" ] || die 2 ".env.example of the release not found next to the Compose file" \
    "run update.sh from the files of the release (git checkout v$TARGET, or the copied release)"

# Only the lines needed are read from the env file; it is never sourced, no value is printed.
env_value() {  # env_value NAME DEFAULT
    local value
    value="$(awk -v n="$1" '
        index($0, n "=") == 1 { v = substr($0, length(n) + 2) }
        END {
            sub(/^[ \t]+/, "", v); sub(/[ \t\r]+$/, "", v)
            if (v ~ /^".*"$/ || v ~ /^\x27.*\x27$/) v = substr(v, 2, length(v) - 2)
            printf "%s", v
        }' "$ENV_FILE")"
    printf '%s' "${value:-$2}"
}
# Settings: the environment wins over lines in the env file (as for backup.sh).
MAX_AGE_HOURS="${UPDATE_BACKUP_MAX_AGE_HOURS:-$(env_value UPDATE_BACKUP_MAX_AGE_HOURS 24)}"
MIN_FREE_MB="${UPDATE_MIN_FREE_MB:-$(env_value UPDATE_MIN_FREE_MB 3072)}"
READY_TIMEOUT="${UPDATE_READY_TIMEOUT:-$(env_value UPDATE_READY_TIMEOUT 180)}"
SKIP_PULL="${SKIP_PULL:-$(env_value SKIP_PULL 0)}"
for n in "$MAX_AGE_HOURS" "$MIN_FREE_MB" "$READY_TIMEOUT"; do
    [[ "$n" =~ ^[0-9]+$ ]] || die 2 "UPDATE_* settings must be whole numbers"
done

set_env_value() {  # set_env_value NAME VALUE: in place (same file, mode and owner)
    local tmp
    tmp="$(mktemp "$(dirname "$ENV_FILE")/.env.update.XXXXXX")"
    awk -v n="$1" -v v="$2" '
        index($0, n "=") == 1 { if (!done) print n "=" v; done = 1; next }
        { print }
        END { if (!done) print n "=" v }' "$ENV_FILE" > "$tmp"
    cat "$tmp" > "$ENV_FILE"
    rm -f "$tmp"
}
names_of() {  # names_of <file> [all]: variable names set in a file (commented ones with "all")
    if [ "${2:-}" = all ]; then
        awk 'match($0, /^#?[ \t]*[A-Z][A-Z0-9_]*=/) { s = substr($0, RSTART, RLENGTH); gsub(/[# \t=]/, "", s); print s }' "$1" | sort -u
    else
        awk 'match($0, /^[A-Z][A-Z0-9_]*=/) { print substr($0, 1, RLENGTH - 1) }' "$1" | sort -u
    fi
}
json_field() {
    sed -n "s/^  \"$2\": \"\{0,1\}\([^\",]*\)\"\{0,1\},\{0,1\}$/\1/p" "$1" | awk 'NR == 1'
}

compose() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }
new_compose() { APP_VERSION="$TARGET" compose "$@"; }
running_services() { compose ps --status running --services 2>/dev/null || true; }
is_running() { running_services | awk -v s="$1" '$0 == s { f = 1 } END { exit !f }'; }
db_revisions() {
    compose exec -T db sh -c 'exec psql -X -q -t -A -U postgres -d "$APP_DB_NAME" -v ON_ERROR_STOP=1 -c "SELECT version_num FROM alembic_version ORDER BY 1"' \
        | awk 'NF { printf "%s%s", (n++ ? " " : ""), $1 }'
}
ready_ok() {  # /ready: status ok and database, redis, schema, worker, ocr-worker all "ok..."
    compose exec -T app python -c '
import json, sys, urllib.error, urllib.request
try:
    body = urllib.request.urlopen("http://127.0.0.1:8000/ready", timeout=5).read()
except urllib.error.HTTPError as exc:
    body = exc.read()
data = json.loads(body)
checks = data.get("checks", {})
need = ("database", "redis", "schema", "worker", "ocr-worker")
sys.exit(0 if data.get("status") == "ok" and all(str(checks.get(n, "")).startswith("ok") for n in need) else 1)
' >/dev/null 2>&1
}
wait_ready() {  # wait_ready <seconds>
    local deadline=$(( $(date +%s) + $1 ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if ready_ok; then return 0; fi
        sleep 2
    done
    return 1
}

STARTED="$(date +%s)"
CURRENT="$(env_value APP_VERSION "")"
PREFIX="$(env_value IMAGE_PREFIX ghcr.io/change-me/baza-wiedzy)"
[ -n "$CURRENT" ] || die 2 "APP_VERSION is not set in the env file"

# The files that update.sh runs from must be exactly release $TARGET (decided 2026-12-17):
# a git checkout at tag v$TARGET with no local changes except .env and logs/ (both ignored by
# git), or an unpacked release tree of offline_bundle.sh. Prints the problem, nothing when OK.
release_files_problem() {  # release_files_problem <directory>
    local dir="$1" top tags changes version
    if top="$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null)"; then
        tags="$(git -C "$top" tag --points-at HEAD 2>/dev/null)"
        if ! printf '%s\n' "$tags" | awk -v t="v$TARGET" '$0 == t { f = 1 } END { exit !f }'; then
            echo "the checkout in $top is not at tag v$TARGET (it is at $(git -C "$top" describe --tags --always 2>/dev/null || echo unknown))"
            return
        fi
        changes="$(git -C "$top" status --porcelain --untracked-files=all 2>/dev/null \
            | awk '{ p = substr($0, 4) } p != ".env" && p !~ /^logs\// { n++ } END { print n + 0 }')"
        [ "$changes" = 0 ] || echo "the checkout in $top has $changes local change(s) (git status lists them)"
        return
    fi
    if [ -f "$dir/RELEASE" ] && [ -f "$dir/RELEASE.sha256" ]; then
        version="$(awk 'NR == 1 { print $1 }' "$dir/RELEASE")"
        if [ "$version" != "$TARGET" ]; then
            echo "the release files in $dir are release ${version:-unknown}, not $TARGET"
            return
        fi
        if ! (cd "$dir" && sha256sum --check --quiet --strict RELEASE.sha256 >/dev/null 2>&1); then
            echo "files in $dir differ from RELEASE.sha256 (changed or missing; sha256sum -c RELEASE.sha256 lists them)"
            return
        fi
        changes="$(cd "$dir" && comm -13 <(sed 's/^[0-9a-f]*  //' RELEASE.sha256 | sort) \
            <(find . -type f ! -path ./.env ! -path './logs/*' ! -path './secrets/*' ! -name RELEASE \
                ! -name RELEASE.sha256 -printf '%P\n' | sort) | awk 'END { print NR }')"
        [ "$changes" = 0 ] || echo "$dir has $changes file(s) that are not part of release $TARGET"
        return
    fi
    echo "$dir is neither a git checkout nor unpacked release files of offline_bundle.sh"
}

# --- 1. checks that change nothing --------------------------------------------------------
ops_lock "$PROJECT" || die 5 "a backup, restore, update or rollback of project $PROJECT is running" \
    "wait until it has finished, then run update.sh again"
if [ "${UPDATE_ALLOW_UNRELEASED:-0}" = 1 ]; then
    log "note: release files not checked (UPDATE_ALLOW_UNRELEASED=1, tests and development only)"
else
    for dir in "$(cd "$(dirname "$COMPOSE_FILE")" && pwd)" "$PROJECT_DIR"; do
        problem="$(release_files_problem "$dir")"
        [ -z "$problem" ] || die 18 "$problem" \
            "on the server: git fetch --tags && git checkout v$TARGET (git stash or git checkout -- . discards local changes); offline: unpack baza-wiedzy-release-$TARGET.tar.gz as described in Offline server; then run update.sh again"
    done
fi
docker info >/dev/null 2>&1 || die 2 "Docker does not answer" "start Docker (systemctl start docker)"
log "update of project $PROJECT: $CURRENT -> $TARGET$( [ "$DRY_RUN" = 1 ] && echo ' (dry run: nothing is changed)')"

missing="$(comm -23 <(names_of "$EXAMPLE") <(names_of "$ENV_FILE"))"
if [ -n "$missing" ]; then
    die 11 "the env file misses variables of release $TARGET: $(echo "$missing" | tr '\n' ' ')" \
        "add them to $ENV_FILE (meaning and defaults: .env.example of the release), then run update.sh again"
fi
unknown="$(comm -13 <(names_of "$EXAMPLE" all) <(names_of "$ENV_FILE"))"
[ -z "$unknown" ] || log "note: variables not in .env.example of $TARGET (no longer used?): $(echo "$unknown" | tr '\n' ' ')"
new_compose config -q >/dev/null 2>&1 || die 11 "docker compose config fails with the Compose file and env file of release $TARGET" \
    "run: APP_VERSION=$TARGET docker compose --env-file $ENV_FILE config -q (it names the problem)"
log "checks: env file has every variable of the release, Compose file valid"

is_running db || die 2 "the database of project $PROJECT does not run" \
    "start the installation (docker compose up -d) and run update.sh again; a stopped installation is updated by starting it with the new APP_VERSION"
REVISIONS="$(db_revisions)" || die 2 "cannot read the schema version from the database"
[ -n "$REVISIONS" ] || die 2 "the database has no schema version (not migrated?)"

root="$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || echo /)"
[ -d "$root" ] || root="/"
free_mb="$(df -Pm "$root" | awk 'NR == 2 { print $4 }')"
[ "${free_mb:-0}" -ge "$MIN_FREE_MB" ] || die 6 "only ${free_mb} MB free for Docker images ($root), need $MIN_FREE_MB" \
    "free space (docker image prune removes unused images, but keep those of releases with backups, ADR-042)"
log "checks: ${free_mb} MB free for Docker"

IMAGES=("$PREFIX-app:$TARGET" "$PREFIX-worker:$TARGET" "$PREFIX-db:$TARGET" "$PREFIX-proxy:$TARGET")
absent=()
for image in "${IMAGES[@]}"; do
    docker image inspect "$image" >/dev/null 2>&1 || absent+=("$image")
done
if [ "${#absent[@]}" -gt 0 ]; then
    if [ "$SKIP_PULL" = 1 ]; then
        die 12 "images of release $TARGET are not loaded: ${absent[*]}" \
            "load the offline bundle of $TARGET (docker load -i baza-wiedzy-images-$TARGET.tar, Offline server)"
    fi
    log "images: pulling release $TARGET (nothing is stopped yet)"
    new_compose pull --quiet app worker ocr-worker db proxy redis >/dev/null 2>&1 \
        || die 12 "cannot pull the images of release $TARGET" \
            "check the version, the network and docker login ghcr.io (First installation)"
fi
log "checks: images of $TARGET present"

read -r -a REV_ARRAY <<< "$REVISIONS"
compare="$(docker run --rm --network none --entrypoint baza-wiedzy "$PREFIX-app:$TARGET" schema-compare "${REV_ARRAY[@]}" 2>/dev/null | awk 'NR == 1')" \
    || die 1 "image $PREFIX-app:$TARGET does not answer \`baza-wiedzy schema-compare\` (the command exists from release 0.7.0 on)" \
        "to go back to an older release use scripts/rollback.sh $TARGET; otherwise check that the image starts (docker run --rm --entrypoint baza-wiedzy $PREFIX-app:$TARGET --version)"
case "$compare" in
    older) MIGRATIONS="yes" ;;
    same) MIGRATIONS="none" ;;
    newer) die 10 "the database schema is newer than release $TARGET" \
        "going back to an older release is a rollback: scripts/rollback.sh $TARGET" ;;
    *) die 1 "unexpected answer of schema-compare" ;;
esac
log "checks: schema of the database vs $TARGET: $compare (migrations: $MIGRATIONS)"

# Already there? (Same version, same schema, everything runs on the new images and is ready.)
if [ "$CURRENT" = "$TARGET" ] && [ "$MIGRATIONS" = none ]; then
    current_ok=1
    for svc in app worker ocr-worker; do
        image="$(compose ps --format '{{.Image}}' "$svc" 2>/dev/null | awk 'NR == 1')"
        [ "$image" = "$PREFIX-$([ "$svc" = ocr-worker ] && echo worker || echo "$svc"):$TARGET" ] || current_ok=0
    done
    if [ "$current_ok" = 1 ] && ready_ok; then
        log "already at $TARGET and ready: nothing to do"
        exit 0
    fi
    log "APP_VERSION is already $TARGET but not everything runs on it: finishing the update"
fi

# A fresh backup of this project (the newest successful one, from backup.sh).
latest="$("$PROJECT_DIR/scripts/backup.sh" status --latest --env-file "$ENV_FILE" --project "$PROJECT" 2>/dev/null)" || latest=""
fresh=0
if [ -n "$latest" ]; then
    b_project="$(json_field "$latest/manifest.json" compose_project)"
    b_created="$(json_field "$latest/manifest.json" created_at)"
    b_age=$(( $(date +%s) - $(date -u -d "$b_created" +%s 2>/dev/null || echo 0) ))
    if [ "$b_project" = "$PROJECT" ] && [ "$b_age" -le $(( MAX_AGE_HOURS * 3600 )) ]; then
        fresh=1
        log "checks: backup $(basename "$latest") is $(( b_age / 60 )) minutes old"
    fi
fi
if [ "$fresh" = 0 ]; then
    if [ "$RUN_BACKUP" = 0 ]; then
        die 13 "no backup of project $PROJECT younger than $MAX_AGE_HOURS hours" \
            "run update.sh again with --backup (it runs scripts/backup.sh first), or run scripts/backup.sh yourself"
    fi
    if [ "$DRY_RUN" = 1 ]; then
        log "plan: run scripts/backup.sh first (no fresh backup)"
    else
        log "backup: no fresh backup, running scripts/backup.sh"
        rc=0
        "$PROJECT_DIR/scripts/backup.sh" --env-file "$ENV_FILE" --project "$PROJECT" || rc=$?
        # 3: the backup is done, only the copy off the machine failed (it can be repeated).
        if [ "$rc" != 0 ] && [ "$rc" != 3 ]; then
            die 13 "the backup failed (backup.sh exit $rc); nothing was changed" \
                "see Backup, Troubleshooting in deployment-operations.md; then run update.sh again"
        fi
    fi
fi

if [ "$DRY_RUN" = 1 ]; then
    log "plan: stop worker and ocr-worker; migrate ($MIGRATIONS); APP_VERSION=$TARGET in the env file; start everything with the images of $TARGET; /ready; login page, search probe, search-check"
    log "dry run: every check passed, nothing was changed"
    exit 0
fi

# --- 2. the update ------------------------------------------------------------------------
mkdir -p "$(dirname "$LOG_FILE")"
LOGGING=1
log "update $CURRENT -> $TARGET started (migrations: $MIGRATIONS)"
# rollback.sh needs the Compose file of the release it goes back to: keep it beside the logs.
RELEASES="$(dirname "$LOG_FILE")/releases"
if [ "$CURRENT" != "$TARGET" ]; then
    printf '%s\n' "$CURRENT" > "$(dirname "$LOG_FILE")/update.previous"
    if [ ! -f "$RELEASES/$CURRENT/docker-compose.yml" ]; then
        mkdir -p "$RELEASES/$CURRENT"
        if git -C "$PROJECT_DIR" show "v$CURRENT:docker-compose.yml" > "$RELEASES/$CURRENT/docker-compose.yml" 2>/dev/null; then
            log "kept the Compose file of $CURRENT for a rollback (from git tag v$CURRENT)"
        else
            rm -f "$RELEASES/$CURRENT/docker-compose.yml"
            log "note: no Compose file of $CURRENT kept (no git tag v$CURRENT); a rollback needs it (--compose-file)"
        fi
    fi
fi
mkdir -p "$RELEASES/$TARGET"
cp "$COMPOSE_FILE" "$RELEASES/$TARGET/docker-compose.yml"

log "stopping worker and ocr-worker (users keep working on $CURRENT)"
compose stop worker ocr-worker >/dev/null 2>&1 || die 1 "cannot stop the workers" "docker compose ps; then run update.sh again"

log "migrate"
if ! new_compose run --rm -T --no-deps app baza-wiedzy migrate; then
    die 14 "the migration failed; $CURRENT still serves users, worker and ocr-worker are stopped" \
        "read the error above, fix it and run update.sh again; to go on with $CURRENT meanwhile: docker compose up -d worker ocr-worker; if the database is damaged: restore the backup from before the update (Restore)"
fi

set_env_value APP_VERSION "$TARGET"
log "APP_VERSION=$TARGET written to the env file; starting $TARGET"
DOWN_START="$(date +%s)"
if ! compose up -d --remove-orphans >/dev/null 2>&1; then
    die 15 "docker compose up failed with release $TARGET" \
        "docker compose ps and docker compose logs; go back with scripts/rollback.sh $CURRENT"
fi
if ! wait_ready "$READY_TIMEOUT"; then
    die 15 "release $TARGET is not ready after $READY_TIMEOUT s (/ready must report 5 x ok)" \
        "docker compose logs app worker ocr-worker; go back with scripts/rollback.sh $CURRENT (the schema stays: migrations are expand-only)"
fi
DOWN=$(( $(date +%s) - DOWN_START ))
log "ready: /ready 5 x ok (the application was unavailable for about $DOWN s)"

# --- 3. checks after the update -----------------------------------------------------------
failed=()
compose exec -T app python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/login", timeout=10)' >/dev/null 2>&1 \
    || failed+=("login page")
probe="$(compose exec -T app baza-wiedzy search-probe 2>/dev/null | awk 'NR == 1')" || failed+=("search probe")
[ -z "$probe" ] || log "after the update: $probe"
if ! compose exec -T app baza-wiedzy search-check >/dev/null 2>&1; then
    failed+=("search-check")
fi
TOOK=$(( $(date +%s) - STARTED ))
if [ "${#failed[@]}" -gt 0 ]; then
    die 16 "updated to $TARGET in $TOOK s and running, but checks failed: ${failed[*]}" \
        "login page / search probe: docker compose logs app; search-check: docker compose exec app baza-wiedzy reindex-search --missing (--all when the changelog of $TARGET says so)"
fi
log "updated $CURRENT -> $TARGET in $TOOK s (unavailable about $DOWN s); login page, search probe and search-check OK"
