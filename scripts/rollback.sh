#!/usr/bin/env bash
# Go back to the previous release after an update (Phase 6 stage C, ADR-043).
#
#   scripts/rollback.sh [<version>] [--dry-run] [options]
#
# <version>: the release to go back to (default: the one update.sh replaced, logs/update.previous).
# The database keeps its newer schema: migrations are expand-only, so the older release runs on
# it. Refused when a migration in between is marked as contract (the older release cannot run
# on the schema): then only a restore of the backup from before the update helps (Restore).
# Options: --env-file <file> (default ./.env), --project <Compose project> (default
# baza-wiedzy), --compose-file <file> (the Compose file of the OLDER release; default: the copy
# update.sh kept in logs/releases/<version>/, else from git tag v<version>), --dry-run.
#
# Order: lock -> images of the older release (pulled or loaded before anything stops) -> the
# schema is not older than that release -> no contract migration in between (asked of the
# current image) -> stop worker and ocr-worker -> APP_VERSION in the env file -> start
# everything with the older images -> /ready -> search-check (reindex what differs) and
# previews --missing.
#
# Honest limits: data written by the newer release stays in the database; columns and tables
# it added are ignored by the older one; a document of a format or a feature the older release
# does not know may behave as it did before that release. See deployment-operations.md.
#
# Exit codes: 0 rolled back (or already at that version), 1 unexpected failure, 2 usage or
# configuration error, 5 a backup, restore, update or rollback of the project is running,
# 10 the database is older than that release (that is an update: update.sh), 12 images of
# that release not available, 15 the older release does not become ready, 16 running, but the
# search index or previews could not be reconciled, 17 a contract migration is in between
# (restore the backup from before the update instead).
#
# Output and logs/update.log: versions, counts, durations; never secrets, file names or titles.
set -Eeuo pipefail
umask 077
trap 'rc=$?; if [[ $- == *e* ]]; then printf "%s ERROR: unexpected failure at line %s (exit %s)\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$LINENO" "$rc" >&2; fi' ERR

PROG="rollback.sh"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE=""
PROJECT="baza-wiedzy"
DRY_RUN=0
TARGET=""
LOG_FILE="${UPDATE_LOG:-$PROJECT_DIR/logs/update.log}"

log() {
    local line
    line="$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"
    printf '%s\n' "$line"
    if [ "$DRY_RUN" = 0 ] && [ -n "${LOGGING:-}" ]; then printf '%s %s\n' "$PROG" "$line" >> "$LOG_FILE"; fi
}
die() {
    local code="$1"; shift
    log "ERROR: $1" >&2
    [ $# -lt 2 ] || log "  what to do: $2" >&2
    exit "$code"
}
usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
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
for tool in docker flock awk; do
    command -v "$tool" >/dev/null 2>&1 || die 2 "$tool is not installed"
done
[ -r "$ENV_FILE" ] || die 2 "env file not readable (--env-file)"
if [ "$DRY_RUN" = 0 ]; then  # every real run leaves its lines in the log, refusals included
    mkdir -p "$(dirname "$LOG_FILE")"
    LOGGING=1
fi
STATE_DIR="$(dirname "$LOG_FILE")"
if [ -z "$TARGET" ]; then
    [ -r "$STATE_DIR/update.previous" ] || die 2 "give the version to go back to (no $STATE_DIR/update.previous from update.sh)"
    TARGET="$(awk 'NR == 1' "$STATE_DIR/update.previous")"
fi
[[ "$TARGET" =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ ]] || die 2 "not a version: use the release number without v, e.g. 0.6.0"

env_value() {  # env_value NAME DEFAULT (the env file is never sourced, no value is printed)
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
READY_TIMEOUT="${UPDATE_READY_TIMEOUT:-$(env_value UPDATE_READY_TIMEOUT 180)}"
SKIP_PULL="${SKIP_PULL:-$(env_value SKIP_PULL 0)}"
[[ "$READY_TIMEOUT" =~ ^[0-9]+$ ]] || die 2 "UPDATE_READY_TIMEOUT must be a whole number"

set_env_value() {  # in place: same file, mode and owner
    local tmp
    tmp="$(mktemp "$(dirname "$ENV_FILE")/.env.rollback.XXXXXX")"
    awk -v n="$1" -v v="$2" '
        index($0, n "=") == 1 { if (!done) print n "=" v; done = 1; next }
        { print }
        END { if (!done) print n "=" v }' "$ENV_FILE" > "$tmp"
    cat "$tmp" > "$ENV_FILE"
    rm -f "$tmp"
}

CURRENT="$(env_value APP_VERSION "")"
PREFIX="$(env_value IMAGE_PREFIX ghcr.io/change-me/baza-wiedzy)"
[ -n "$CURRENT" ] || die 2 "APP_VERSION is not set in the env file"

# The Compose file of the older release.
if [ -z "$COMPOSE_FILE" ]; then
    COMPOSE_FILE="$STATE_DIR/releases/$TARGET/docker-compose.yml"
    if [ ! -r "$COMPOSE_FILE" ] && [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$STATE_DIR/releases/$TARGET"
        git -C "$PROJECT_DIR" show "v$TARGET:docker-compose.yml" > "$COMPOSE_FILE" 2>/dev/null || rm -f "$COMPOSE_FILE"
    fi
    if [ ! -r "$COMPOSE_FILE" ] && [ "$DRY_RUN" = 1 ]; then
        COMPOSE_FILE="$(mktemp)"
        git -C "$PROJECT_DIR" show "v$TARGET:docker-compose.yml" > "$COMPOSE_FILE" 2>/dev/null || rm -f "$COMPOSE_FILE"
    fi
    [ -r "$COMPOSE_FILE" ] || die 2 "no Compose file of release $TARGET" \
        "give the docker-compose.yml of $TARGET with --compose-file (from the release, or git show v$TARGET:docker-compose.yml)"
fi
CURRENT_COMPOSE="$PROJECT_DIR/docker-compose.yml"
# --project-directory: relative paths of any Compose file (./secrets/tls, ./secrets/ldap) are
# the installation's, also for the copy of an older release kept in logs/releases/.
compose() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }
old_compose() { APP_VERSION="$TARGET" compose "$@"; }
running_services() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$CURRENT_COMPOSE" --env-file "$ENV_FILE" ps --status running --services 2>/dev/null || true; }
is_running() { running_services | awk -v s="$1" '$0 == s { f = 1 } END { exit !f }'; }
ready_ok() {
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

STARTED="$(date +%s)"
ops_lock "$PROJECT" || die 5 "a backup, restore, update or rollback of project $PROJECT is running" \
    "wait until it has finished, then run rollback.sh again"
docker info >/dev/null 2>&1 || die 2 "Docker does not answer" "start Docker (systemctl start docker)"
log "rollback of project $PROJECT: $CURRENT -> $TARGET$( [ "$DRY_RUN" = 1 ] && echo ' (dry run: nothing is changed)')"
if [ "$CURRENT" = "$TARGET" ] && ready_ok; then
    log "already at $TARGET and ready: nothing to do"
    exit 0
fi
is_running db || die 2 "the database of project $PROJECT does not run" "start it: docker compose up -d db"

IMAGES=("$PREFIX-app:$TARGET" "$PREFIX-worker:$TARGET" "$PREFIX-db:$TARGET" "$PREFIX-proxy:$TARGET")
for image in "${IMAGES[@]}"; do
    if ! docker image inspect "$image" >/dev/null 2>&1; then
        [ "$SKIP_PULL" != 1 ] || die 12 "images of release $TARGET are not loaded" \
            "load the offline bundle of $TARGET (docker load -i baza-wiedzy-images-$TARGET.tar)"
        log "images: pulling release $TARGET (nothing is stopped yet)"
        old_compose pull --quiet app worker ocr-worker db proxy redis >/dev/null 2>&1 \
            || die 12 "cannot pull the images of release $TARGET" "check the version, the network and docker login ghcr.io"
        break
    fi
done

REVISIONS="$(docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$CURRENT_COMPOSE" --env-file "$ENV_FILE" exec -T db sh -c 'exec psql -X -q -t -A -U postgres -d "$APP_DB_NAME" -v ON_ERROR_STOP=1 -c "SELECT version_num FROM alembic_version ORDER BY 1"' \
    | awk 'NF { printf "%s%s", (n++ ? " " : ""), $1 }')" || die 2 "cannot read the schema version from the database"
read -r -a REV_ARRAY <<< "$REVISIONS"
# The same comparison as `baza-wiedzy schema-compare` (from 0.7.0), written with the functions
# every release since 0.6.0 has, so that it also runs in the image of an older release.
answer="$(docker run --rm --network none --entrypoint python "$PREFIX-app:$TARGET" -c '
import sys
from alembic.script import ScriptDirectory
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.db.migrate import applied_revisions, expected_heads, make_config
cfg = make_config(Settings())
script = ScriptDirectory.from_config(cfg)
expected = expected_heads(cfg)
def known(rev):
    try:
        return script.get_revision(rev) is not None
    except Exception:
        return False
revs = sys.argv[1:]
if not all(known(r) for r in revs):
    print("newer")
elif expected <= applied_revisions(script, revs):
    print("same")
else:
    print("older")
print("code heads: " + " ".join(sorted(expected)))
' "${REV_ARRAY[@]}" 2>/dev/null)" \
    || die 1 "cannot compare the database schema with release $TARGET (releases before 0.6.0: Rollback by hand)"
compare="$(printf '%s\n' "$answer" | awk 'NR == 1')"
heads="$(printf '%s\n' "$answer" | sed -n 's/^code heads: //p')"
case "$compare" in
    older) die 10 "the database schema is older than release $TARGET" "that is an update: scripts/update.sh $TARGET" ;;
    same|newer) ;;
    *) die 1 "unexpected answer of schema-compare" ;;
esac
log "checks: images of $TARGET present; schema of the database vs $TARGET: $compare"

if [ "$compare" = newer ]; then
    read -r -a HEADS <<< "$heads"
    rc=0
    docker run --rm --network none --entrypoint baza-wiedzy "$PREFIX-app:$CURRENT" rollback-check "${HEADS[@]}" >/dev/null 2>&1 || rc=$?
    case "$rc" in
        0) log "checks: migrations since $TARGET are expand-only: $TARGET runs on this schema" ;;
        3) die 17 "a contract migration lies between $TARGET and the database: $TARGET cannot run on it" \
            "restore the backup from before the update with release $TARGET (deployment-operations.md, Restore); data written since that backup is lost" ;;
        *) die 1 "cannot ask release $CURRENT whether $TARGET runs on this schema (rollback-check exit $rc)" \
            "rollback-check exists from release 0.7.0 on; for an older release follow Rollback by hand in deployment-operations.md" ;;
    esac
fi

if [ "$DRY_RUN" = 1 ]; then
    log "plan: stop worker and ocr-worker; APP_VERSION=$TARGET in the env file; start everything with the images and Compose file of $TARGET; /ready; search-check (reindex what differs); previews --missing"
    log "dry run: every check passed, nothing was changed"
    exit 0
fi

mkdir -p "$STATE_DIR"
LOGGING=1
log "rollback $CURRENT -> $TARGET started"
docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$CURRENT_COMPOSE" --env-file "$ENV_FILE" stop worker ocr-worker >/dev/null 2>&1 \
    || die 1 "cannot stop the workers" "docker compose ps; then run rollback.sh again"
set_env_value APP_VERSION "$TARGET"
log "APP_VERSION=$TARGET written to the env file; starting $TARGET"
DOWN_START="$(date +%s)"
compose up -d --remove-orphans >/dev/null 2>&1 || die 15 "docker compose up failed with release $TARGET" \
    "docker compose ps and logs; to return to $CURRENT: scripts/update.sh $CURRENT from the files of $CURRENT"
deadline=$(( $(date +%s) + READY_TIMEOUT ))
until ready_ok; do
    [ "$(date +%s)" -lt "$deadline" ] || die 15 "release $TARGET is not ready after $READY_TIMEOUT s" \
        "docker compose logs app worker; if it cannot run on this schema: restore the backup from before the update (Restore)"
    sleep 2
done
DOWN=$(( $(date +%s) - DOWN_START ))
log "ready: /ready 5 x ok on the newer schema (unavailable about $DOWN s)"

# Reconciliation: what the newer release indexed or rendered may differ for the older one.
failed=()
if ! compose exec -T app baza-wiedzy search-check >/dev/null 2>&1; then
    log "search-check: differences, reindexing them"
    compose exec -T app baza-wiedzy reindex-search --missing >/dev/null 2>&1 || failed+=("reindex-search --missing")
    compose exec -T app baza-wiedzy search-check >/dev/null 2>&1 || failed+=("search-check")
fi
compose exec -T app baza-wiedzy previews --missing >/dev/null 2>&1 || failed+=("previews --missing")
TOOK=$(( $(date +%s) - STARTED ))
if [ "${#failed[@]}" -gt 0 ]; then
    die 16 "rolled back to $TARGET in $TOOK s and running, but failed: ${failed[*]}" \
        "run the command in the app container to see why (docker compose exec app baza-wiedzy ...)"
fi
log "rolled back $CURRENT -> $TARGET in $TOOK s (unavailable about $DOWN s); search-check OK, previews queued"
log "  next: fix the cause, then update again with scripts/update.sh from the files of the newer release"
