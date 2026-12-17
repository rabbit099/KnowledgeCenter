#!/usr/bin/env bash
# Values for monitoring (Zabbix; Phase 6 stage E, deployment-operations.md, Monitoring).
#
#   scripts/monitor.sh collect [--env-file <file>] [--project <name>] [--compose-file <file>]
#   scripts/monitor.sh get <key>      one value for a Zabbix UserParameter (reads the file only)
#   scripts/monitor.sh keys           every key with its value
#
# `collect` runs as root from the metrics timer (every 5 minutes) and writes the values to
# MONITOR_FILE (default logs/metrics.json; mode 644): one number per key, no names, no text.
# The Zabbix agent then needs neither Docker nor root, only read access to that file.
# `get` refuses values older than MONITOR_MAX_AGE seconds (900): the item becomes unsupported,
# so a stopped timer is noticed (key metrics_age_seconds always answers).
#
# Keys: ready_http (HTTP status of /ready inside the app container; 0 = no answer),
# ready_ok_checks (how many of database, redis, schema, worker, ocr-worker are ok; 5 expected),
# queue_<q>_waiting / _unfinished (waiting + in progress) / _retrying / _dead for q in
# ingestion, ocr, preview, search; backup_age_seconds and backup_last_exit_code (-1: none),
# restore_drill_age_seconds and restore_drill_last_exit_code (-1: never ran), and for the
# Docker data, the logs and BACKUP_DIR: disk_<x>_free_bytes, disk_<x>_free_percent;
# size_database_bytes, size_originals_bytes, size_derived_bytes, size_logs_bytes; collected_epoch.
#
# Exit codes: 0 ok, 1 collect could not read everything (the keys it could not read are -1)
# or get: no such key / stale file, 2 usage error.
# shellcheck disable=SC2016  # "$..." in single quotes is expanded inside the containers, on purpose
set -Eeuo pipefail
umask 022

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.yml"
PROJECT="baza-wiedzy"
FILE="${MONITOR_FILE:-$PROJECT_DIR/logs/metrics.json}"
MAX_AGE="${MONITOR_MAX_AGE:-900}"
QUEUES="ingestion ocr preview search"

usage() { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
[ $# -gt 0 ] || usage
COMMAND="$1"; shift
KEY=""
if [ "$COMMAND" = get ]; then [ $# -gt 0 ] || usage; KEY="$1"; shift; fi
while [ $# -gt 0 ]; do
    case "$1" in
        --env-file) [ $# -ge 2 ] || usage; ENV_FILE="$2"; shift ;;
        --project) [ $# -ge 2 ] || usage; PROJECT="$2"; shift ;;
        --compose-file) [ $# -ge 2 ] || usage; COMPOSE_FILE="$2"; shift ;;
        *) usage ;;
    esac
    shift
done

value_of() {  # value_of <key>: the number in the file, or nothing
    awk -v k="\"$1\":" '$1 == k { v = $2; sub(/,$/, "", v); print v }' "$FILE" 2>/dev/null
}

case "$COMMAND" in
    get)
        [ -r "$FILE" ] || { echo "no metrics file (is the metrics timer installed?)" >&2; exit 1; }
        collected="$(value_of collected_epoch)"
        age=$(( $(date +%s) - ${collected:-0} ))
        if [ "$KEY" = metrics_age_seconds ]; then echo "$age"; exit 0; fi
        [ "$age" -le "$MAX_AGE" ] || { echo "metrics are $age s old (the metrics timer does not run)" >&2; exit 1; }
        v="$(value_of "$KEY")"
        [ -n "$v" ] || { echo "no such key: $KEY (scripts/monitor.sh keys)" >&2; exit 1; }
        echo "$v"; exit 0 ;;
    keys)
        [ -r "$FILE" ] || { echo "no metrics file" >&2; exit 1; }
        sed -n 's/^  "\([a-z0-9_]*\)": \(-\{0,1\}[0-9]*\),\{0,1\}$/\1 \2/p' "$FILE"; exit 0 ;;
    collect) ;;
    *) usage ;;
esac

[ -r "$ENV_FILE" ] || { echo "env file not readable (--env-file)" >&2; exit 2; }
compose() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }
declare -A M
num() { if [[ "${1:-}" =~ ^-?[0-9]+$ ]]; then printf '%s' "$1"; else printf '%s' -1; fi; }

# /ready inside the app container (the proxy is checked by Zabbix itself, see the docs)
read -r code ok < <(compose exec -T app python -c '
import json, urllib.error, urllib.request
try:
    r = urllib.request.urlopen("http://127.0.0.1:8000/ready", timeout=5); code, body = r.status, r.read()
except urllib.error.HTTPError as exc:
    code, body = exc.code, exc.read()
checks = json.loads(body).get("checks", {})
need = ("database", "redis", "schema", "worker", "ocr-worker")
print(code, sum(str(checks.get(n, "")).startswith("ok") for n in need))
' 2>/dev/null || echo "0 0")
M[ready_http]="$(num "$code")"; M[ready_ok_checks]="$(num "$ok")"

# queues (Dramatiq in Redis): waiting list, all unfinished messages, delayed retries, dead letters
queue_out="$(compose exec -T redis sh -c 'for q in '"$QUEUES"'; do
    echo "$q $(redis-cli llen "dramatiq:$q") $(redis-cli hlen "dramatiq:$q.msgs") $(redis-cli hlen "dramatiq:$q.DQ.msgs") $(redis-cli zcard "dramatiq:$q.XQ")"
done' 2>/dev/null || true)"
for q in $QUEUES; do
    read -r _ w u r d < <(awk -v q="$q" '$1 == q' <<< "$queue_out"; echo)
    M[queue_${q}_waiting]="$(num "${w:-}")"; M[queue_${q}_unfinished]="$(num "${u:-}")"
    M[queue_${q}_retrying]="$(num "${r:-}")"; M[queue_${q}_dead]="$(num "${d:-}")"
done

# backups and the restore drill
age="$("$PROJECT_DIR/scripts/backup.sh" status --age-seconds --env-file "$ENV_FILE" --project "$PROJECT" 2>/dev/null || true)"
[[ "$age" =~ ^[0-9]+$ ]] || age=-1
M[backup_age_seconds]="$age"
BACKUP_DIR="${BACKUP_DIR:-$(ops_env_value "$ENV_FILE" BACKUP_DIR /var/backups/baza-wiedzy)}"
last="$(sed -n 's/^  "last_exit_code": \([0-9]*\),\{0,1\}$/\1/p' "$BACKUP_DIR/status.json" 2>/dev/null || true)"
M[backup_last_exit_code]="${last:--1}"
drill="${RESTORE_DRILL_STATUS:-$PROJECT_DIR/logs/restore-drill.json}"
d_epoch="$(sed -n 's/^  "last_success_epoch": \([0-9]*\),\{0,1\}$/\1/p' "$drill" 2>/dev/null || true)"
d_code="$(sed -n 's/^  "last_exit_code": \([0-9]*\),\{0,1\}$/\1/p' "$drill" 2>/dev/null || true)"
if [ -n "$d_epoch" ] && [ "$d_epoch" != 0 ]; then M[restore_drill_age_seconds]=$(( $(date +%s) - d_epoch )); else M[restore_drill_age_seconds]=-1; fi
M[restore_drill_last_exit_code]="${d_code:--1}"

# disk space: Docker data (volumes: database, files, queue), the logs, the backups
root="$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || echo /)"; [ -d "$root" ] || root=/
mkdir -p "$(dirname "$FILE")"
for pair in "docker:$root" "logs:$(dirname "$FILE")" "backup:$BACKUP_DIR"; do
    name="${pair%%:*}"; path="${pair#*:}"
    read -r avail pct < <(df -PB1 "$path" 2>/dev/null | awk 'NR == 2 { gsub(/%/, "", $5); print $4, 100 - $5 }'; echo)
    M[disk_${name}_free_bytes]="$(num "${avail:-}")"; M[disk_${name}_free_percent]="$(num "${pct:-}")"
done
sizes="$(compose exec -T app sh -c 'cd "${STORAGE_DIR:-/data/storage}" && for d in originals derived; do if [ -d "$d" ]; then du -sb "$d"; else echo "0 $d"; fi; done' 2>/dev/null || true)"
M[size_originals_bytes]="$(num "$(awk '$2 == "originals" { print $1 }' <<< "$sizes")")"
M[size_derived_bytes]="$(num "$(awk '$2 == "derived" { print $1 }' <<< "$sizes")")"
M[size_logs_bytes]="$(num "$(du -sb "$(dirname "$FILE")" 2>/dev/null | awk '{ print $1 }')")"
M[size_database_bytes]="$(num "$(compose exec -T db sh -c 'psql -X -t -A -U postgres -d "$APP_DB_NAME" -c "SELECT pg_database_size(current_database())"' 2>/dev/null | awk 'NR == 1')")"
M[collected_epoch]="$(date +%s)"

tmp="$(mktemp "$FILE.XXXXXX")"
{
    echo "{"
    n=0
    while read -r k; do
        n=$((n + 1)); sep=","; [ "$n" = "${#M[@]}" ] && sep=""
        printf '  "%s": %s%s\n' "$k" "${M[$k]}" "$sep"
    done < <(printf '%s\n' "${!M[@]}" | LC_ALL=C sort)
    echo "}"
} > "$tmp"
chmod 644 "$tmp"
mv "$tmp" "$FILE"
# -1 means "could not read" except for backups and the drill, where it means "none yet"
for k in "${!M[@]}"; do
    case "$k" in backup_*|restore_drill_*) continue ;; esac
    if [ "${M[$k]}" = -1 ]; then echo "could not read $k" >&2; exit 1; fi
done
