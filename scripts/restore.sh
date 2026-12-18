#!/usr/bin/env bash
# Restore a backup of scripts/backup.sh (Phase 6 stage B, ADR-041) into an EMPTY installation:
# a new machine, or a separate Compose project on the same machine (--project, with its own
# env file: other DOCKER_SUBNET/BACKEND_SUBNET/PROXY_IP and ports).
#
#   scripts/restore.sh <backup dir> --identity <age private key> [options]
#   scripts/restore.sh <backup dir> --dry-run [options]       the plan and every check; no change
#
# Options: --env-file <file> (default ./.env of the target), --project <Compose project>
# (default baza-wiedzy), --compose-file <file> (default ./docker-compose.yml),
# --force-overwrite (the target has data: remove its database, files and queue first; refused
# while any of its services runs), --any-db-image (the db image differs from the one in the
# manifest: restore anyway and rebuild the search index).
#
# Order: checksums -> target checks (empty? running? same schema and db image as the backup?)
# -> database (pg_restore, one transaction) -> files -> migrate -> storage-cleanup --dry-run
# (brake: versions without files) and storage-cleanup (files of deleted versions) ->
# reprocess --after-restore (the job queue is not in the backup) -> search-check (reindex what
# differs) -> previews --missing -> start everything -> /ready -> counts against the manifest.
#
# Exit codes: 0 restored, 1 failed (the target may be half restored: fix the cause and run
# again with --force-overwrite), 2 usage or configuration error, 4 the backup does not verify,
# 5 a backup, restore, update or rollback of this project is running (one lock, ADR-043), 8 the target has data (give
# --force-overwrite), 9 the target runs and has data (never overwritten: stop it first),
# 10 the backup is from another release (schema or db image; see the message).
#
# The scripts may be newer than the release of the backup. Release 0.6.0 has no commands for a
# restore (schema-compare, storage-cleanup --dry-run, reprocess --after-restore came with
# 0.7.0): restore.sh then does these steps itself, with the same result.
#
# Output: counts, durations and random IDs only; never file names, titles or secrets.
# shellcheck disable=SC2016  # "$..." in single quotes is expanded inside the containers, on purpose
set -Eeuo pipefail
umask 077
# An unexpected failure (set -e) says where; checked failures in `set +e` blocks stay quiet.
trap 'rc=$?; if [[ $- == *e* ]]; then printf "%s ERROR: unexpected failure at line %s (exit %s)\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$LINENO" "$rc" >&2; fi' ERR

PROG="restore.sh"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.yml"
PROJECT="baza-wiedzy"
DRY_RUN=0
FORCE=0
ANY_DB_IMAGE=0
IDENTITY=""
BACKUP=""

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { local code="$1"; shift; log "ERROR: $*" >&2; exit "$code"; }
usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

# --- arguments ----------------------------------------------------------------------------
[ $# -gt 0 ] || usage
case "$1" in -h|--help) usage ;; -*) die 2 "the first argument is the backup directory" ;; esac
BACKUP="$1"; shift
while [ $# -gt 0 ]; do
    case "$1" in
        --identity) [ $# -ge 2 ] || die 2 "--identity needs a file"; IDENTITY="$2"; shift ;;
        --env-file) [ $# -ge 2 ] || die 2 "--env-file needs a file"; ENV_FILE="$2"; shift ;;
        --project) [ $# -ge 2 ] || die 2 "--project needs a name"; PROJECT="$2"; shift ;;
        --compose-file) [ $# -ge 2 ] || die 2 "--compose-file needs a file"; COMPOSE_FILE="$2"; shift ;;
        --dry-run) DRY_RUN=1 ;;
        --force-overwrite) FORCE=1 ;;
        --any-db-image) ANY_DB_IMAGE=1 ;;
        -h|--help) usage ;;
        *) die 2 "unknown argument: $1 (see $PROG --help)" ;;
    esac
    shift
done
[ -d "$BACKUP" ] || die 2 "no such backup directory"
BACKUP="$(cd "$BACKUP" && pwd)"
[ -r "$ENV_FILE" ] || die 2 "env file of the target not readable (--env-file)"
if [ "$DRY_RUN" = 0 ]; then
    [ -n "$IDENTITY" ] || die 2 "--identity <age private key> is needed (or --dry-run)"
    [ -r "$IDENTITY" ] || die 2 "the identity file is not readable"
fi
for tool in docker age sha256sum flock; do
    command -v "$tool" >/dev/null 2>&1 || die 2 "$tool is not installed (see deployment-operations.md, Restore)"
done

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
json_field() {  # json_field <file> <name>: a top-level string or number value
    sed -n "s/^  \"$2\": \"\{0,1\}\([^\",]*\)\"\{0,1\},\{0,1\}$/\1/p" "$1" | awk 'NR == 1'
}

compose() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }
app_run() { compose run --rm -T --no-deps app "$@"; }
psql_db() { compose exec -T db sh -c 'exec psql -X -q -t -A -U postgres -d "$APP_DB_NAME" -v ON_ERROR_STOP=1' ; }
volume() { printf '%s_%s' "$PROJECT" "$1"; }
has_volume() { docker volume inspect "$(volume "$1")" >/dev/null 2>&1; }
running_services() { compose ps --status running --services 2>/dev/null || true; }
is_running() { running_services | awk -v s="$1" '$0 == s { f = 1 } END { exit !f }'; }

STARTED="$(date +%s)"
MANIFEST="$BACKUP/manifest.json"

# --- 1. the backup ------------------------------------------------------------------------
log "backup: checksums and encryption"
"$PROJECT_DIR/scripts/backup.sh" verify "$BACKUP" >/dev/null || die 4 "the backup does not verify (scripts/backup.sh verify $BACKUP)"
B_VERSION="$(json_field "$MANIFEST" app_version)"
B_DOCUMENTS="$(json_field "$MANIFEST" documents)"
B_VERSIONS="$(json_field "$MANIFEST" versions)"
B_FILES="$(json_field "$MANIFEST" files)"
B_DB_ID="$(json_field "$MANIFEST" db_image_id)"
B_DB_DIGEST="$(json_field "$MANIFEST" db_repo_digest)"
B_REVISIONS="$(sed -n 's/^  "schema_revisions": \[\(.*\)\],$/\1/p' "$MANIFEST" | tr -d '",')"
[ -n "$B_REVISIONS" ] || die 4 "the manifest has no schema revisions"
log "backup: release $B_VERSION, $B_DOCUMENTS documents, $B_VERSIONS versions, $B_FILES files, created $(json_field "$MANIFEST" created_at)"

# --- 2. the target ------------------------------------------------------------------------
if [ "$DRY_RUN" = 0 ]; then
    ops_lock "$PROJECT" || die 5 "a backup, restore, update or rollback of project $PROJECT is running"
fi
T_VERSION="$(env_value APP_VERSION "")"
T_PREFIX="$(env_value IMAGE_PREFIX ghcr.io/change-me/baza-wiedzy)"
[ -n "$T_VERSION" ] || die 2 "APP_VERSION is not set in the env file of the target"
APP_IMAGE="$T_PREFIX-app:$T_VERSION"
DB_IMAGE="$T_PREFIX-db:$T_VERSION"
for image in "$APP_IMAGE" "$DB_IMAGE"; do
    if ! docker image inspect "$image" >/dev/null 2>&1; then
        # Also in a dry run: the checks need the images (pulling changes no installation).
        log "pulling the images of release $T_VERSION"
        compose pull --quiet app worker ocr-worker db proxy \
            || die 1 "image $image is not on this machine and cannot be pulled (see the message above): check IMAGE_PREFIX and APP_VERSION in the env file, the network and docker login ghcr.io, or load the offline bundle of release $T_VERSION (docker load -i baza-wiedzy-images-$T_VERSION.tar)"
    fi
done

# Same schema as the code of the target release? The migrations are read from its app image
# (not from git or logs/releases/), also when that release is older than these scripts.
read -r -a REVISIONS <<< "$B_REVISIONS"
errors="$(mktemp)"
trap 'rm -f "$errors"' EXIT
answer="$(ops_schema_compare "$APP_IMAGE" "$errors" "${REVISIONS[@]}")" \
    || die 1 "cannot read the migrations of release $T_VERSION from image $APP_IMAGE: $(ops_last_line "$errors"). Check that the image starts (docker run --rm --entrypoint python $APP_IMAGE --version) and is a release from 0.6.0 on (older ones cannot be restored with this script); damaged image: docker pull it or load the offline bundle of $T_VERSION again"
compare="$(printf '%s\n' "$answer" | awk 'NR == 1')"
# Does the release have the commands for a restore (0.7.0 and later)? argparse: exit 2 = no.
OWN_COMMANDS=1
rc=0
docker run --rm --network none --entrypoint baza-wiedzy "$APP_IMAGE" schema-compare --help >/dev/null 2>"$errors" || rc=$?
case "$rc" in
    0) ;;
    2) OWN_COMMANDS=0
       log "release $T_VERSION has no commands for a restore (they came with 0.7.0): this script does those steps itself" ;;
    *) die 1 "image $APP_IMAGE does not run baza-wiedzy (exit $rc): $(ops_last_line "$errors")" ;;
esac
case "$compare" in
    same) log "schema: the backup matches the migrations of release $T_VERSION" ;;
    older) die 10 "the backup is from an older schema (release $B_VERSION): restore it with release $B_VERSION (APP_VERSION=$B_VERSION in the env file), then update with scripts/update.sh" ;;
    newer) die 10 "the backup is from a newer schema (release $B_VERSION) than release $T_VERSION: restore it with release $B_VERSION (APP_VERSION=$B_VERSION in the env file)" ;;
    *) die 1 "unexpected answer of schema-compare" ;;
esac
# Same db image (the full-text index depends on the Polish dictionary inside it)?
t_db_id="$(docker image inspect -f '{{.Id}}' "$DB_IMAGE")"
t_db_digests="$(docker image inspect -f '{{range .RepoDigests}}{{.}} {{end}}' "$DB_IMAGE")"
REINDEX_ALL=0
if [ "$t_db_id" = "$B_DB_ID" ] || { [ -n "$B_DB_DIGEST" ] && [[ " $t_db_digests " == *" $B_DB_DIGEST "* ]]; }; then
    log "db image: the same as in the backup"
elif [ "$ANY_DB_IMAGE" = 1 ]; then
    log "db image: differs from the backup (--any-db-image): the search index is rebuilt after the restore"
    REINDEX_ALL=1
else
    die 10 "the db image of release $T_VERSION is not the one of the backup (release $B_VERSION, manifest db_image_id/db_repo_digest): use release $B_VERSION, or --any-db-image to restore anyway and rebuild the search index"
fi
[ "$T_VERSION" = "$B_VERSION" ] || log "note: target release $T_VERSION, backup release $B_VERSION (same schema and db image)"

# Empty? Running?
running="$(running_services | awk 'NF' | sort | tr '\n' ' ')"
data=""
if has_volume pgdata; then
    if is_running db; then
        tables="$(echo "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';" | psql_db)"
        [ "$tables" = 0 ] || data="database ($tables tables)"
    else
        data="database volume"  # not started, so not inspected: treated as data
    fi
fi
if has_volume storage; then
    files_there="$(docker run --rm --network none -v "$(volume storage):/s:ro" --entrypoint sh "$APP_IMAGE" \
        -c 'find /s/originals /s/.batches -type f 2>/dev/null | head -n 1 | wc -l')"
    [ "$files_there" = 0 ] || data="${data:+$data, }files"
fi
log "target: project $PROJECT, release $T_VERSION, running: ${running:-nothing}, data: ${data:-none}"
if [ -n "$data" ]; then
    for svc in app worker ocr-worker proxy; do
        if [[ " $running " == *" $svc "* ]]; then
            die 9 "project $PROJECT is running ($svc) and has data: never overwritten. To replace it on purpose: make a backup of it, stop it (docker compose -p $PROJECT stop), then run again with --force-overwrite"
        fi
    done
    [ "$FORCE" = 1 ] || die 8 "project $PROJECT has data ($data): give --force-overwrite to remove it first (make a backup of it before)"
fi

if [ "$DRY_RUN" = 1 ]; then
    log "dry run: every check passed; a real run would"
    [ -z "$data" ] || echo "  remove the volumes $(volume pgdata), $(volume storage), $(volume redis-data)"
    echo "  restore $B_DOCUMENTS documents, $B_VERSIONS versions and $B_FILES files into project $PROJECT"
    [ "$REINDEX_ALL" = 0 ] || echo "  rebuild the search index (reindex-search --all: another db image)"
    echo "  then migrate, storage-cleanup, reprocess --after-restore, search-check, previews --missing, start, /ready"
    exit 0
fi

# --- 3. restore ---------------------------------------------------------------------------
if [ -n "$data" ]; then
    log "removing the database, files and queue of project $PROJECT (--force-overwrite)"
    compose stop >/dev/null 2>&1 || true
    compose rm -f -s >/dev/null 2>&1 || true
    for v in pgdata storage redis-data; do
        if has_volume "$v"; then docker volume rm "$(volume "$v")" >/dev/null; fi
    done
fi
compose up -d --wait --wait-timeout 180 db redis >/dev/null 2>&1 || die 1 "db and redis of project $PROJECT do not start"
tables="$(echo "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';" | psql_db)"
[ "$tables" = 0 ] || die 1 "the database of project $PROJECT is not empty"

log "database"
set +e
age -d -i "$IDENTITY" "$BACKUP/db.dump.age" \
    | compose exec -T db sh -c 'pg_restore -U postgres -d "$APP_DB_NAME" --no-owner --role "$APP_DB_USER" --single-transaction --exit-on-error; rc=$?; cat > /dev/null; exit $rc' \
    2> "${XDG_RUNTIME_DIR:-/tmp}/restore-$PROJECT.err"
rc=("${PIPESTATUS[@]}")
set -e
if [ "${rc[0]}" != 0 ] || [ "${rc[1]}" != 0 ]; then
    die 1 "database restore failed (age ${rc[0]}, pg_restore ${rc[1]}; details: ${XDG_RUNTIME_DIR:-/tmp}/restore-$PROJECT.err)"
fi
rm -f "${XDG_RUNTIME_DIR:-/tmp}/restore-$PROJECT.err"

log "files"
set +e
age -d -i "$IDENTITY" "$BACKUP/files.tar.age" | app_run sh -c 'exec tar -xf - -C /data/storage'
rc=("${PIPESTATUS[@]}")
set -e
[ "${rc[0]}" = 0 ] && [ "${rc[1]}" = 0 ] || die 1 "file restore failed (age ${rc[0]}, tar ${rc[1]})"

log "migrate"
app_run baza-wiedzy migrate | sed 's/^/  /' || die 1 "migrate failed"

storage_check() {  # every version has its original file? (storage-cleanup --dry-run)
    if [ "$OWN_COMMANDS" = 1 ]; then app_run baza-wiedzy storage-cleanup --dry-run; return; fi
    echo 'SELECT storage_key FROM doc_versions;' | psql_db | app_run python -c '
import sys
from pathlib import Path
keys = sys.stdin.read().split()
root = Path("/data/storage/originals")
missing = sum(not (root / k[:2] / k[2:4] / k).is_file() for k in keys)
print(f"Versions without their original file: {missing} of {len(keys)}.")
sys.exit(1 if missing else 0)'
}
requeue() {  # work that was only in the queue, every started attempt counts as interrupted
    if [ "$OWN_COMMANDS" = 1 ]; then app_run baza-wiedzy reprocess --after-restore; return; fi
    # No worker runs yet. Previews are not in the backup: "ready" ones have lost their files.
    psql_db <<'SQL' || return 1
BEGIN;
UPDATE doc_versions SET processing_started_at = NULL WHERE processing_status = 'processing';
UPDATE doc_versions SET ocr_status = 'queued' WHERE ocr_status = 'running';
UPDATE doc_versions SET preview_status = NULL, preview_pages = NULL, preview_truncated = NULL
 WHERE preview_status = 'ready';
COMMIT;
SQL
    app_run baza-wiedzy reprocess --stuck
}

log "storage: check (dry run), then remove the files of deleted versions"
if ! storage_check | sed 's/^/  /'; then
    die 1 "storage check failed: versions without their original file (see above); the restore is incomplete"
fi
app_run baza-wiedzy storage-cleanup | sed 's/^/  /' || die 1 "storage-cleanup failed"

log "reconcile: the job queue is not in the backup"
requeue | sed 's/^/  /' || die 1 "queueing the interrupted work failed (reprocess)"
if [ "$REINDEX_ALL" = 1 ]; then
    log "search index: rebuild (another db image)"
    app_run baza-wiedzy reindex-search --all | sed 's/^/  /' || die 1 "reindex-search --all failed"
fi
log "search index: check"
if ! app_run baza-wiedzy search-check | sed 's/^/  /'; then
    app_run baza-wiedzy reindex-search --missing | sed 's/^/  /' || die 1 "reindex-search --missing failed"
    app_run baza-wiedzy search-check | sed 's/^/  /' || die 1 "the search index still differs after reindex-search --missing"
fi
log "page previews"
app_run baza-wiedzy previews --missing | sed 's/^/  /' || die 1 "previews --missing failed"

log "starting project $PROJECT"
compose up -d >/dev/null 2>&1 || die 1 "the services do not start"
ready=0
for _ in $(seq 90); do
    if compose exec -T app python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/ready", timeout=5)' >/dev/null 2>&1; then
        ready=1; break
    fi
    sleep 2
done
[ "$ready" = 1 ] || die 1 "/ready does not answer 200 within 3 minutes (docker compose -p $PROJECT logs app)"

documents="$(echo 'SELECT count(*) FROM doc_documents;' | psql_db)"
versions="$(echo 'SELECT count(*) FROM doc_versions;' | psql_db)"
files="$(compose exec -T app sh -c 'find /data/storage/originals -type f | wc -l')"
if [ "$documents" != "$B_DOCUMENTS" ] || [ "$versions" != "$B_VERSIONS" ] || [ "$files" != "$B_FILES" ]; then
    die 1 "counts differ from the manifest: documents $documents/$B_DOCUMENTS, versions $versions/$B_VERSIONS, files $files/$B_FILES"
fi
log "restored into project $PROJECT: $documents documents, $versions versions, $files files, /ready ok, $(( $(date +%s) - STARTED )) s"
