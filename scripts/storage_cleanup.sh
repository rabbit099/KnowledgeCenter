#!/usr/bin/env bash
# Weekly storage cleanup of a running installation (Phase 6 stage E; systemd timer or cron,
# see deployment-operations.md, Schedule): `baza-wiedzy storage-cleanup` in the app container,
# under the operations lock (never during a backup, restore, update or rollback).
#
#   scripts/storage_cleanup.sh [--dry-run] [--env-file <file>] [--project <name>] [--compose-file <file>]
#
# It removes files of interrupted uploads, expired upload batches, files of deleted versions
# whose removal failed and originals no version refers to (with the brake of ADR-038: above
# max(10, 1 %) orphans nothing is removed and the exit code is 1). --dry-run runs
# `storage-cleanup --dry-run` (counts only, nothing removed).
#
# Exit codes: 0 done, 1 the cleanup reported a problem (brake, files still failing, versions
# without their original file: see its output), 2 usage or configuration error (also: the app
# does not run), 5 a backup, restore, update or rollback of the project is running (try later).
# Output: counts only (storage keys are random IDs); never file names or titles.
set -Eeuo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.yml"
PROJECT="baza-wiedzy"
DRY_RUN=0

log() { printf '%s storage_cleanup.sh %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { local code="$1"; shift; log "ERROR: $*" >&2; exit "$code"; }
usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --env-file) [ $# -ge 2 ] || die 2 "--env-file needs a file"; ENV_FILE="$2"; shift ;;
        --project) [ $# -ge 2 ] || die 2 "--project needs a name"; PROJECT="$2"; shift ;;
        --compose-file) [ $# -ge 2 ] || die 2 "--compose-file needs a file"; COMPOSE_FILE="$2"; shift ;;
        -h|--help) usage ;;
        *) die 2 "unknown argument: $1 (see --help)" ;;
    esac
    shift
done
[ -r "$ENV_FILE" ] || die 2 "env file not readable (--env-file)"
[ -r "$COMPOSE_FILE" ] || die 2 "Compose file not readable (--compose-file)"
command -v docker >/dev/null 2>&1 || die 2 "docker is not installed"

compose() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }

ops_lock "$PROJECT" || die 5 "a backup, restore, update or rollback of project $PROJECT is running; the next run will clean up"
compose ps --status running --services 2>/dev/null | awk '$0 == "app" { f = 1 } END { exit !f }' \
    || die 2 "the app of project $PROJECT does not run"

started="$(date +%s)"
args=(storage-cleanup)
[ "$DRY_RUN" = 0 ] || args+=(--dry-run)
rc=0
compose exec -T app baza-wiedzy "${args[@]}" || rc=$?
if [ "$rc" != 0 ]; then
    die 1 "storage-cleanup$( [ "$DRY_RUN" = 1 ] && echo ' --dry-run') exit $rc after $(( $(date +%s) - started )) s (see the lines above; deployment-operations.md, Troubleshooting)"
fi
log "storage-cleanup$( [ "$DRY_RUN" = 1 ] && echo ' --dry-run (nothing removed)') done in $(( $(date +%s) - started )) s"
