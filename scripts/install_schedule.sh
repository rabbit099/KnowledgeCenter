#!/usr/bin/env bash
# Install (or remove) the schedule of an installation as systemd timers (Phase 6 stage E,
# deployment-operations.md, Schedule): nightly backup, weekly storage cleanup, metrics for
# Zabbix every 5 minutes, optionally a monthly restore test in a separate project; plus the
# logrotate rule for logs/*.log. Cron alternative: scripts/systemd/cron.example.
#
#   sudo scripts/install_schedule.sh [--dry-run] [--with-restore-drill] [--env-file <file>] [--project <name>]
#   sudo scripts/install_schedule.sh --uninstall [--dry-run] [--project <name>]
#
# Times (systemd OnCalendar; environment, or lines in the env file; the environment wins):
#   SCHEDULE_BACKUP           "*-*-* 02:15:00"  (night window, measured: a backup slows searching)
#   SCHEDULE_STORAGE_CLEANUP  "Sun *-*-* 03:30:00"
#   SCHEDULE_METRICS          "*:0/5"
#   SCHEDULE_RESTORE_DRILL    "Sun *-*-01..07 04:30:00"  (first Sunday of the month; only with
#                              --with-restore-drill, which needs RESTORE_DRILL_IDENTITY)
# Running it again brings the installed units to this state (changed units are rewritten, the
# restore test removed when --with-restore-drill is not given); logs are never removed.
# Options for tests: --unit-dir (default /etc/systemd/system), --logrotate-dir (default
# /etc/logrotate.d), --no-systemctl (write files only), --log-dir (default <installation>/logs:
# the directory in the units and the logrotate rule; an installation keeps the default, because
# update.sh and monitor.sh write to logs/ as well).
#
# Exit codes: 0 done (or nothing to change), 1 failure (systemctl, a file not writable),
# 2 usage or configuration error (also: not root), 3 the rendered units or times do not
# verify (systemd-analyze; nothing was installed).
set -Eeuo pipefail
umask 022

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
TEMPLATES="$PROJECT_DIR/scripts/systemd"
ENV_FILE="$PROJECT_DIR/.env"
PROJECT="baza-wiedzy"
UNIT_DIR="/etc/systemd/system"
LOGROTATE_DIR="/etc/logrotate.d"
LOG_DIR="$PROJECT_DIR/logs"
DRY_RUN=0
UNINSTALL=0
DRILL=0
SYSTEMCTL=1

log() { printf '%s install_schedule.sh %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { local code="$1"; shift; log "ERROR: $*" >&2; exit "$code"; }
usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --uninstall) UNINSTALL=1 ;;
        --with-restore-drill) DRILL=1 ;;
        --env-file) [ $# -ge 2 ] || die 2 "--env-file needs a file"; ENV_FILE="$2"; shift ;;
        --project) [ $# -ge 2 ] || die 2 "--project needs a name"; PROJECT="$2"; shift ;;
        --unit-dir) [ $# -ge 2 ] || die 2 "--unit-dir needs a directory"; UNIT_DIR="$2"; shift ;;
        --logrotate-dir) [ $# -ge 2 ] || die 2 "--logrotate-dir needs a directory"; LOGROTATE_DIR="$2"; shift ;;
        --log-dir) [ $# -ge 2 ] || die 2 "--log-dir needs a directory"; LOG_DIR="$2"; shift ;;
        --no-systemctl) SYSTEMCTL=0 ;;
        -h|--help) usage ;;
        *) die 2 "unknown argument: $1 (see --help)" ;;
    esac
    shift
done
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die 2 "not a Compose project name: $PROJECT"
[[ "$PROJECT_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die 2 "the installation directory must be a path without spaces or special characters"
[[ "$LOG_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die 2 "--log-dir must be an absolute path without spaces or special characters"
if [ "$DRY_RUN" = 0 ] && [ "$SYSTEMCTL" = 1 ] && [ "$(id -u)" != 0 ]; then
    die 2 "run as root (sudo), or with --dry-run"
fi
UNIT="$PROJECT"
JOBS=(backup storage-cleanup metrics restore-drill)
installed_files() {  # every file this script may have installed for the project
    local job
    for job in "${JOBS[@]}"; do printf '%s\n' "$UNIT_DIR/$UNIT-$job.service" "$UNIT_DIR/$UNIT-$job.timer"; done
    printf '%s\n' "$LOGROTATE_DIR/$UNIT"
}
systemctl_do() {
    if [ "$SYSTEMCTL" = 0 ]; then return 0; fi
    if [ "$DRY_RUN" = 1 ]; then log "plan: systemctl $*"; return 0; fi
    systemctl "$@" || die 1 "systemctl $* failed"
}

# --- uninstall ----------------------------------------------------------------------------
if [ "$UNINSTALL" = 1 ]; then
    found=0
    for job in "${JOBS[@]}"; do
        if [ -f "$UNIT_DIR/$UNIT-$job.timer" ]; then systemctl_do disable --now "$UNIT-$job.timer"; fi
    done
    while read -r f; do
        [ -e "$f" ] || continue
        found=$((found + 1))
        if [ "$DRY_RUN" = 1 ]; then log "plan: remove $f"; else rm -f "$f"; log "removed $f"; fi
    done < <(installed_files)
    [ "$found" = 0 ] || systemctl_do daemon-reload
    log "uninstall of project $PROJECT: $found file(s)$( [ "$DRY_RUN" = 1 ] && echo ' would be removed (dry run)'); logs/ is kept"
    exit 0
fi

# --- render -------------------------------------------------------------------------------
[ -r "$ENV_FILE" ] || die 2 "env file not readable (--env-file)"
ENV_FILE="$(cd "$(dirname "$ENV_FILE")" && pwd)/$(basename "$ENV_FILE")"
[[ "$ENV_FILE" =~ ^/[A-Za-z0-9._/-]+$ ]] || die 2 "the env file path must not contain spaces or special characters"
setting() { local v="${!1:-}"; [ -n "$v" ] || v="$(ops_env_value "$ENV_FILE" "$1" "$2")"; printf '%s' "$v"; }
declare -A WHEN=(
    [backup]="$(setting SCHEDULE_BACKUP '*-*-* 02:15:00')"
    [storage-cleanup]="$(setting SCHEDULE_STORAGE_CLEANUP 'Sun *-*-* 03:30:00')"
    [metrics]="$(setting SCHEDULE_METRICS '*:0/5')"
    [restore-drill]="$(setting SCHEDULE_RESTORE_DRILL 'Sun *-*-01..07 04:30:00')"
)
WANTED=(backup storage-cleanup metrics)
if [ "$DRILL" = 1 ]; then
    identity="$(setting RESTORE_DRILL_IDENTITY /etc/baza-wiedzy/restore-drill.key)"
    [ -r "$identity" ] || [ "$DRY_RUN" = 1 ] || die 2 "--with-restore-drill: the drill key is not readable (RESTORE_DRILL_IDENTITY; deployment-operations.md, Schedule)"
    WANTED+=(restore-drill)
fi
owner="$(stat -c %U "$PROJECT_DIR")"; group="$(stat -c %G "$PROJECT_DIR")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
render() {  # render <template> <out> [<OnCalendar>]
    local when="${3:-}"
    [[ "$when" =~ ^[A-Za-z0-9\ :*./,~-]*$ ]] || die 2 "not an OnCalendar expression: $when"
    sed -e "s|@DIR@|$PROJECT_DIR|g" -e "s|@LOG_DIR@|$LOG_DIR|g" -e "s|@ENV_FILE@|$ENV_FILE|g" -e "s|@PROJECT@|$PROJECT|g" \
        -e "s|@UNIT@|$UNIT|g" -e "s|@ON_CALENDAR@|$when|g" -e "s|@OWNER@|$owner|g" -e "s|@GROUP@|$group|g" \
        "$1" > "$2"
}
for job in "${WANTED[@]}"; do
    render "$TEMPLATES/$job.service.in" "$WORK/$UNIT-$job.service"
    render "$TEMPLATES/$job.timer.in" "$WORK/$UNIT-$job.timer" "${WHEN[$job]}"
done
render "$TEMPLATES/logrotate.in" "$WORK/logrotate"

# --- verify (before anything is installed) ------------------------------------------------
if command -v systemd-analyze >/dev/null 2>&1; then
    for job in "${WANTED[@]}"; do
        systemd-analyze calendar "${WHEN[$job]}" >/dev/null 2>&1 \
            || die 3 "SCHEDULE_${job^^} is not a valid OnCalendar expression: ${WHEN[$job]} (systemd-analyze calendar)"
    done
    out="$(cd "$WORK" && SYSTEMD_LOG_LEVEL=warning systemd-analyze verify --man=no ./*.service ./*.timer 2>&1 \
        | awk '!/docker.service/ && NF')" || true
    [ -z "$out" ] || { printf '%s\n' "$out" >&2; die 3 "the rendered units do not verify (systemd-analyze verify)"; }
    log "units verified (systemd-analyze verify, calendar)"
else
    log "note: systemd-analyze not found, units not verified"
fi

# --- install: only what differs -----------------------------------------------------------
changed=0
place() {  # place <rendered> <target>
    if [ -f "$2" ] && cmp -s "$1" "$2"; then return 0; fi
    changed=$((changed + 1))
    if [ "$DRY_RUN" = 1 ]; then log "plan: $([ -f "$2" ] && echo update || echo install) $2"; return 0; fi
    install -m 644 "$1" "$2" || die 1 "cannot write $2"
    log "installed $2"
}
[ "$DRY_RUN" = 1 ] || mkdir -p "$UNIT_DIR" "$LOGROTATE_DIR" "$LOG_DIR"
for job in "${WANTED[@]}"; do
    place "$WORK/$UNIT-$job.service" "$UNIT_DIR/$UNIT-$job.service"
    place "$WORK/$UNIT-$job.timer" "$UNIT_DIR/$UNIT-$job.timer"
done
place "$WORK/logrotate" "$LOGROTATE_DIR/$UNIT"
if [ "$DRILL" = 0 ] && [ -f "$UNIT_DIR/$UNIT-restore-drill.timer" ]; then
    systemctl_do disable --now "$UNIT-restore-drill.timer"
    for f in "$UNIT_DIR/$UNIT-restore-drill.timer" "$UNIT_DIR/$UNIT-restore-drill.service"; do
        changed=$((changed + 1))
        if [ "$DRY_RUN" = 1 ]; then log "plan: remove $f (no --with-restore-drill)"; else rm -f "$f"; log "removed $f"; fi
    done
fi
[ "$changed" = 0 ] || systemctl_do daemon-reload
timers=()
for job in "${WANTED[@]}"; do timers+=("$UNIT-$job.timer"); done
systemctl_do enable --now "${timers[@]}"
for job in "${WANTED[@]}"; do log "timer $UNIT-$job: ${WHEN[$job]}"; done
log "schedule of project $PROJECT: $changed change(s)$( [ "$DRY_RUN" = 1 ] && echo ' planned (dry run: nothing written)'); check with: systemctl list-timers '$UNIT-*'"
