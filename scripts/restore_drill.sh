#!/usr/bin/env bash
# Periodic restore test on the server (Phase 6 stage E; OFF by default, see
# deployment-operations.md, Schedule): the newest backup of the installation is restored into a
# SEPARATE Compose project (<project>-drill) with scripts/restore.sh, which checks /ready and the
# counts against the manifest; then the drill project is removed again.
#
#   scripts/restore_drill.sh [--dry-run] [--keep] [--env-file <file>] [--project <name>] [--compose-file <file>]
#
# The drill runs the release of the backup (app_version in its manifest), which right after an
# update is the previous one: its images must still be on the machine or in the registry.
#
# Never touches the installation: the drill project must be named <something>-drill and differ
# from --project (anything else is refused before any change); it gets its own subnets, ports
# bound to 127.0.0.1 only, TLS_MODE=internal and LDAP off; only containers and volumes labelled
# with the drill project are ever removed. The installation's operations lock is held, so no
# backup, update or rollback runs meanwhile (and the drill waits for none: exit 5).
#
# Cost: CPU and memory of a second installation for the duration (20,000 documents: about 3
# minutes, measured RTO of make perf-backup), disk: twice the size of the backup plus
# RESTORE_DRILL_MIN_FREE_MB (checked first, exit 6).
#
# Settings (environment, or lines in the env file; the environment wins):
#   RESTORE_DRILL_IDENTITY   age private key of a recipient of the backups (default
#                            /etc/baza-wiedzy/restore-drill.key; root, mode 400; never in
#                            BACKUP_DIR and never copied to the backup host)
#   RESTORE_DRILL_PROJECT    default <project>-drill
#   RESTORE_DRILL_MIN_FREE_MB (2048), RESTORE_DRILL_HTTP_PORT (18980), RESTORE_DRILL_HTTPS_PORT
#   (18943), RESTORE_DRILL_DOCKER_SUBNET (172.30.201.0/24), RESTORE_DRILL_BACKEND_SUBNET
#   (172.30.203.0/24), RESTORE_DRILL_PROXY_IP (172.30.201.10)
#
# Exit codes: 0 restored and checked (status in logs/restore-drill.json), 1 the restore failed
# (restore.sh output above; the drill project is removed unless --keep), 2 usage or
# configuration error, 3 no successful backup of the project, 5 a backup, restore, update or
# rollback runs, 6 not enough disk space. --dry-run: every check and the plan, no change.
# Output: counts, sizes, durations, random IDs; never file names, titles or secrets.
set -Eeuo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.yml"
PROJECT="baza-wiedzy"
DRY_RUN=0
KEEP=0

log() { printf '%s restore_drill.sh %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { local code="$1"; shift; log "ERROR: $*" >&2; exit "$code"; }
usage() { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --keep) KEEP=1 ;;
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
ENV_FILE="$(cd "$(dirname "$ENV_FILE")" && pwd)/$(basename "$ENV_FILE")"
setting() { local v="${!1:-}"; [ -n "$v" ] || v="$(ops_env_value "$ENV_FILE" "$1" "$2")"; printf '%s' "$v"; }

IDENTITY="$(setting RESTORE_DRILL_IDENTITY /etc/baza-wiedzy/restore-drill.key)"
DRILL="$(setting RESTORE_DRILL_PROJECT "$PROJECT-drill")"
MIN_FREE_MB="$(setting RESTORE_DRILL_MIN_FREE_MB 2048)"
HTTP_PORT="$(setting RESTORE_DRILL_HTTP_PORT 18980)"
HTTPS_PORT="$(setting RESTORE_DRILL_HTTPS_PORT 18943)"
DOCKER_SUBNET="$(setting RESTORE_DRILL_DOCKER_SUBNET 172.30.201.0/24)"
BACKEND_SUBNET="$(setting RESTORE_DRILL_BACKEND_SUBNET 172.30.203.0/24)"
PROXY_IP="$(setting RESTORE_DRILL_PROXY_IP 172.30.201.10)"
STATUS="${RESTORE_DRILL_STATUS:-$PROJECT_DIR/logs/restore-drill.json}"  # environment only (tests)

# --- the guard: the drill can only ever be a separate, recognisable project ---------------
[[ "$DRILL" =~ ^[a-z0-9][a-z0-9_-]*-drill$ ]] || die 2 "the drill project must be named <name>-drill (RESTORE_DRILL_PROJECT)"
[ "$DRILL" != "$PROJECT" ] || die 2 "the drill project equals the installation"
for n in "$MIN_FREE_MB" "$HTTP_PORT" "$HTTPS_PORT"; do [[ "$n" =~ ^[0-9]+$ ]] || die 2 "RESTORE_DRILL_* ports and sizes must be whole numbers"; done
[ "$DOCKER_SUBNET" != "$(ops_env_value "$ENV_FILE" DOCKER_SUBNET x)" ] && [ "$BACKEND_SUBNET" != "$(ops_env_value "$ENV_FILE" BACKEND_SUBNET x)" ] \
    || die 2 "the drill subnets equal those of the installation (RESTORE_DRILL_*_SUBNET)"
for tool in docker flock age; do command -v "$tool" >/dev/null 2>&1 || die 2 "$tool is not installed"; done
[ -r "$IDENTITY" ] || die 2 "the drill key is not readable (RESTORE_DRILL_IDENTITY)"

ops_lock "$PROJECT" || die 5 "a backup, restore, update or rollback of project $PROJECT is running; the drill runs next time"
docker info >/dev/null 2>&1 || die 2 "Docker does not answer"

latest="$("$PROJECT_DIR/scripts/backup.sh" status --latest --env-file "$ENV_FILE" --project "$PROJECT" 2>/dev/null)" \
    || die 3 "no successful backup of project $PROJECT (scripts/backup.sh status)"
# The release that made the backup; the installation may have been updated since.
B_VERSION="$(sed -n 's/^  "app_version": "\([^"]*\)",\{0,1\}$/\1/p' "$latest/manifest.json" | awk 'NR == 1')"
[[ "$B_VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die 1 "the manifest of backup $(basename "$latest") names no release (app_version): make a new backup (scripts/backup.sh)"
I_VERSION="$(ops_env_value "$ENV_FILE" APP_VERSION "")"
size_mb="$(du -sm "$latest" | awk '{ print $1 }')"
root="$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || echo /)"; [ -d "$root" ] || root=/
free_mb="$(df -Pm "$root" | awk 'NR == 2 { print $4 }')"
need_mb=$(( 2 * size_mb + MIN_FREE_MB ))
[ "$free_mb" -ge "$need_mb" ] || die 6 "only $free_mb MB free for Docker ($root), the drill needs $need_mb MB (2 x backup $size_mb MB + $MIN_FREE_MB)"

drill_compose() { docker compose -p "$DRILL" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$DRILL_ENV" "$@"; }
leftovers() {  # containers and volumes that carry the drill project's label
    { docker ps -aq --filter "label=com.docker.compose.project=$DRILL"; docker volume ls -q --filter "label=com.docker.compose.project=$DRILL"; } | awk 'END { print NR }'
}
log "drill of project $PROJECT into $DRILL: backup $(basename "$latest") of release $B_VERSION ($size_mb MB), $free_mb MB free$( [ "$DRY_RUN" = 1 ] && echo ', dry run: nothing is changed')"
if [ "$DRY_RUN" = 1 ]; then
    log "plan: remove leftovers of $DRILL ($(leftovers) container(s)/volume(s)); restore.sh into $DRILL (ports 127.0.0.1:$HTTP_PORT/$HTTPS_PORT, subnets $DOCKER_SUBNET, $BACKEND_SUBNET); /ready and counts; remove $DRILL$( [ "$KEEP" = 1 ] && echo ' (no: --keep)')"
    exit 0
fi

WORK="$(mktemp -d)"
DRILL_ENV="$WORK/drill.env"
awk -v hp="127.0.0.1:$HTTP_PORT" -v sp="127.0.0.1:$HTTPS_PORT" -v ds="$DOCKER_SUBNET" -v bs="$BACKEND_SUBNET" -v ip="$PROXY_IP" -v ver="$B_VERSION" '
    BEGIN { o["HTTP_PORT"] = hp; o["HTTPS_PORT"] = sp; o["DOCKER_SUBNET"] = ds; o["BACKEND_SUBNET"] = bs
            o["PROXY_IP"] = ip; o["APP_VERSION"] = ver; o["TLS_MODE"] = "internal"; o["PUBLIC_HOSTNAME"] = "localhost"
            o["LDAP_ENABLED"] = "false"; o["BACKUP_REMOTE_CMD"] = "" }
    match($0, /^[A-Z][A-Z0-9_]*=/) { n = substr($0, 1, RLENGTH - 1); if (n in o) { print n "=" o[n]; seen[n] = 1; next } }
    { print }
    END { for (n in o) if (!(n in seen)) print n "=" o[n] }' "$ENV_FILE" > "$DRILL_ENV"

if [ "$B_VERSION" != "$I_VERSION" ]; then
    log "the backup is from release $B_VERSION, the installation runs ${I_VERSION:-an unknown release}: the drill runs $B_VERSION"
    # Its own Compose file, when update.sh kept it or its git tag is here; else the current one.
    if [ -r "$PROJECT_DIR/logs/releases/$B_VERSION/docker-compose.yml" ]; then
        COMPOSE_FILE="$PROJECT_DIR/logs/releases/$B_VERSION/docker-compose.yml"
    elif git -C "$PROJECT_DIR" show "v$B_VERSION:docker-compose.yml" > "$WORK/docker-compose.yml" 2>/dev/null; then
        COMPOSE_FILE="$WORK/docker-compose.yml"
    fi
fi

remove_drill() {
    if [ "$(leftovers)" != 0 ]; then
        drill_compose --profile antivirus down -v --remove-orphans >/dev/null 2>&1 || true
    fi
}
finish() {
    local rc=$?
    if [ "$KEEP" = 0 ]; then remove_drill; fi
    rm -rf "$WORK"
    local now; now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    local prev_ok=""; [ -r "$STATUS" ] && prev_ok="$(sed -n 's/^  "last_success_epoch": \([0-9]*\),\{0,1\}$/\1/p' "$STATUS")"
    local ok_epoch="${prev_ok:-0}"; [ "$rc" = 0 ] && ok_epoch="$(date +%s)"
    mkdir -p "$(dirname "$STATUS")"
    printf '{\n  "last_run_at": "%s",\n  "last_exit_code": %s,\n  "last_success_epoch": %s,\n  "duration_seconds": %s,\n  "backup": "%s"\n}\n' \
        "$now" "$rc" "$ok_epoch" "$(( $(date +%s) - STARTED ))" "$(basename "$latest")" > "$STATUS.tmp"
    chmod 644 "$STATUS.tmp"; mv "$STATUS.tmp" "$STATUS"
    if [ "$rc" = 0 ]; then log "drill passed in $(( $(date +%s) - STARTED )) s$( [ "$KEEP" = 1 ] && echo "; $DRILL kept (--keep): remove with docker compose -p $DRILL down -v")"; fi
}
STARTED="$(date +%s)"
trap finish EXIT

if [ "$(leftovers)" != 0 ]; then
    log "removing leftovers of an earlier drill ($DRILL)"
    remove_drill
fi
rc=0
"$PROJECT_DIR/scripts/restore.sh" "$latest" --identity "$IDENTITY" --env-file "$DRILL_ENV" \
    --project "$DRILL" --compose-file "$COMPOSE_FILE" || rc=$?
[ "$rc" = 0 ] || die 1 "restore.sh exit $rc: the backup $(basename "$latest") of release $B_VERSION did NOT restore; the reason is in the restore.sh ERROR line above (deployment-operations.md, Restore)"
