#!/usr/bin/env bash
# Backup of the database and the original files, encrypted with age (Phase 6 stage A, ADR-041).
#
#   scripts/backup.sh [run] [--dry-run]      make a backup (default), or only show the plan
#   scripts/backup.sh verify <dir> [--identity <key file>]
#                                           check sums; with a private key also decrypt and read
#   scripts/backup.sh prune [--dry-run]     apply the retention (also done after every run)
#   scripts/backup.sh status [--age-seconds | --latest]
#                                           last result (status.json), seconds since the last
#                                           success for monitoring (Zabbix), or the directory of
#                                           the last successful backup (update.sh)
# Common options: --env-file <.env> (default ./.env), --project <Compose project>
# (default baza-wiedzy), --compose-file <file> (default ./docker-compose.yml).
#
# A backup is a directory BACKUP_DIR/YYYY-MM-DD_HHMMSS/ with
#   db.dump.age     pg_dump -Fc of the application database, encrypted (streamed, never plain
#                   on disk)
#   files.tar.age   the originals of every version in the dump and .batches/ (held possible
#                   duplicates), encrypted; previews (derived/) are left out: `previews
#                   --missing` renders them again
#   manifest.json   application version, schema revisions, db image, counts, storage keys
#   SHA256SUMS      of the three files above
# It is written as .partial-<stamp>/ and renamed when complete, so a directory with a date
# name is always a whole backup. BACKUP_DIR/status.json holds the last result.
#
# Consistency: the dump is one snapshot. The list of files is read from the dump itself (the
# storage keys of doc_versions), and every version in the dump must have its file in the
# archive. Originals never change; the only way a file goes is a permanent deletion. A version
# in the dump whose file is not in the archive:
#   - deleted meanwhile (no row any more): the backup is inconsistent (it would restore a
#     version without a file); it is discarded and the whole backup is made once more at once;
#     if that fails the same way: exit code 7;
#   - still in the database: the storage is damaged: exit code 1, the IDs are printed.
# A failed or interrupted run never touches an existing backup: the new one is written beside
# them and renamed only when complete and verified; the retention runs only after that.
#
# Configuration (environment, or lines BACKUP_*=... in the env file; the environment wins):
#   BACKUP_DIR             where backups are written (default /var/backups/baza-wiedzy);
#                          never inside the project directory
#   BACKUP_AGE_RECIPIENTS  file with at least two age public keys, one per line (the
#                          administrator's and the spare one kept elsewhere; default
#                          /etc/baza-wiedzy/backup-recipients.txt)
#   BACKUP_REMOTE_CMD      command run after a successful backup and the retention, through
#                          `sh -c` with $1 = the new backup directory and $2 = BACKUP_DIR
#                          (example in deployment-operations.md: rsync over SSH); empty =
#                          local only (status "not configured")
#   BACKUP_KEEP_DAILY / _WEEKLY / _MONTHLY   retention (7 / 4 / 6)
#   BACKUP_MIN_FREE_MB     free space left after the estimated backup (1024)
#   BACKUP_NICE            CPU niceness of dump and archive (10); the I/O class is "idle"
#
# Exit codes: 0 done, 1 backup failed, 2 usage or configuration error, 3 backup done but the
# remote copy failed, 4 verification failed, 5 another backup is running, 6 not enough disk,
# 7 inconsistent twice (versions deleted during both attempts; try again later). Exit code 5
# also when a restore, update or rollback of the same project runs (one lock, ADR-043).
#
# Logs contain counts, sizes and durations only: never file names, titles or secrets.
# shellcheck disable=SC2016  # "$..." in single quotes is expanded inside the containers, on purpose
set -Eeuo pipefail
umask 077
# An unexpected failure (set -e) says where; checked failures in `set +e` blocks stay quiet.
trap 'rc=$?; if [[ $- == *e* ]]; then printf "%s ERROR: unexpected failure at line %s (exit %s)\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$LINENO" "$rc" >&2; fi' ERR

PROG="backup.sh"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=lib/ops.sh
. "$PROJECT_DIR/scripts/lib/ops.sh"
ENV_FILE="$PROJECT_DIR/.env"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.yml"
PROJECT="baza-wiedzy"
COMMAND="run"
DRY_RUN=0
IDENTITY=""
TARGET=""
AGE_SECONDS=0
LATEST=0

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { local code="$1"; shift; log "ERROR: $*" >&2; exit "$code"; }

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

# --- arguments ----------------------------------------------------------------------------
if [ $# -gt 0 ]; then
    case "$1" in
        run|verify|prune|status) COMMAND="$1"; shift ;;
        -h|--help) usage ;;
    esac
fi
if [ "$COMMAND" = "verify" ]; then
    [ $# -gt 0 ] && [ "${1#-}" = "$1" ] || die 2 "verify needs a backup directory"
    TARGET="$1"; shift
fi
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --identity) [ $# -ge 2 ] || die 2 "--identity needs a file"; IDENTITY="$2"; shift ;;
        --env-file) [ $# -ge 2 ] || die 2 "--env-file needs a file"; ENV_FILE="$2"; shift ;;
        --project) [ $# -ge 2 ] || die 2 "--project needs a name"; PROJECT="$2"; shift ;;
        --compose-file) [ $# -ge 2 ] || die 2 "--compose-file needs a file"; COMPOSE_FILE="$2"; shift ;;
        --age-seconds) AGE_SECONDS=1 ;;
        --latest) LATEST=1 ;;
        -h|--help) usage ;;
        *) die 2 "unknown argument: $1 (see $PROG --help)" ;;
    esac
    shift
done
case "$COMMAND" in
    run|prune) ;;
    *) [ "$DRY_RUN" = 0 ] || die 2 "--dry-run is for run and prune" ;;
esac

# --- configuration ------------------------------------------------------------------------
# Only the lines this script needs are read from the env file; it is never sourced, and no
# value is ever printed.
env_value() {  # env_value NAME DEFAULT
    local name="$1" default="$2" value=""
    if [ -n "${!name+x}" ]; then
        printf '%s' "${!name}"
        return
    fi
    if [ -r "$ENV_FILE" ]; then
        value="$(awk -v n="$name" '
            index($0, n "=") == 1 { v = substr($0, length(n) + 2) }
            END {
                sub(/^[ \t]+/, "", v); sub(/[ \t\r]+$/, "", v)
                if (v ~ /^".*"$/ || v ~ /^\x27.*\x27$/) v = substr(v, 2, length(v) - 2)
                printf "%s", v
            }' "$ENV_FILE")"
    fi
    printf '%s' "${value:-$default}"
}

BACKUP_DIR="$(env_value BACKUP_DIR /var/backups/baza-wiedzy)"
RECIPIENTS="$(env_value BACKUP_AGE_RECIPIENTS /etc/baza-wiedzy/backup-recipients.txt)"
REMOTE_CMD="$(env_value BACKUP_REMOTE_CMD "")"
KEEP_DAILY="$(env_value BACKUP_KEEP_DAILY 7)"
KEEP_WEEKLY="$(env_value BACKUP_KEEP_WEEKLY 4)"
KEEP_MONTHLY="$(env_value BACKUP_KEEP_MONTHLY 6)"
MIN_FREE_MB="$(env_value BACKUP_MIN_FREE_MB 1024)"
NICENESS="$(env_value BACKUP_NICE 10)"
APP_VERSION="$(env_value APP_VERSION unknown)"
STATUS_FILE="$BACKUP_DIR/status.json"

for pair in "BACKUP_KEEP_DAILY:$KEEP_DAILY" "BACKUP_KEEP_WEEKLY:$KEEP_WEEKLY" \
            "BACKUP_KEEP_MONTHLY:$KEEP_MONTHLY" "BACKUP_MIN_FREE_MB:$MIN_FREE_MB" \
            "BACKUP_NICE:$NICENESS"; do
    case "${pair#*:}" in
        ''|*[!0-9]*) die 2 "${pair%%:*} must be a whole number" ;;
    esac
done
[ "$NICENESS" -le 19 ] || die 2 "BACKUP_NICE must be 0-19"
[ $((KEEP_DAILY + KEEP_WEEKLY + KEEP_MONTHLY)) -gt 0 ] || die 2 "retention keeps no backup at all"

need() { command -v "$1" >/dev/null 2>&1 || die 2 "$1 is not installed (${2:-see deployment-operations.md})"; }

check_backup_dir() {
    case "$BACKUP_DIR" in
        /*) ;;
        *) die 2 "BACKUP_DIR must be an absolute path" ;;
    esac
    local resolved
    resolved="$(realpath -m "$BACKUP_DIR")"
    case "$resolved/" in
        "$PROJECT_DIR"/*) die 2 "BACKUP_DIR must not be inside the project directory (backups contain all documents)" ;;
    esac
}

# --- retention ----------------------------------------------------------------------------
# Keeps the newest backup of each of the last KEEP_DAILY days, of each of the last KEEP_WEEKLY
# ISO weeks and of each of the last KEEP_MONTHLY months (counted over the days, weeks and
# months that have a backup). Prints "keep <name>" / "remove <name>".
retention_plan() {
    local name day week month
    local -A seen_day=() seen_week=() seen_month=() keep=()
    local days=0 weeks=0 months=0
    while IFS= read -r name; do
        day="${name%%_*}"
        week="$(date -u -d "$day" +%G-%V)"
        month="${day%-*}"
        if [ -z "${seen_day[$day]+x}" ]; then
            seen_day[$day]=1
            if [ "$days" -lt "$KEEP_DAILY" ]; then keep[$name]=1; fi
            days=$((days + 1))
        fi
        if [ -z "${seen_week[$week]+x}" ]; then
            seen_week[$week]=1
            if [ "$weeks" -lt "$KEEP_WEEKLY" ]; then keep[$name]=1; fi
            weeks=$((weeks + 1))
        fi
        if [ -z "${seen_month[$month]+x}" ]; then
            seen_month[$month]=1
            if [ "$months" -lt "$KEEP_MONTHLY" ]; then keep[$name]=1; fi
            months=$((months + 1))
        fi
        if [ -n "${keep[$name]+x}" ]; then echo "keep $name"; else echo "remove $name"; fi
    done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended \
                 -regex '.*/[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{6}' -printf '%f\n' | sort -r)
}

prune() {  # prune <dry-run 0|1>
    local action name kept=0 removed=0
    [ -d "$BACKUP_DIR" ] || { log "prune: $BACKUP_DIR does not exist, nothing to do"; return 0; }
    while read -r action name; do
        if [ "$action" = "keep" ]; then
            kept=$((kept + 1))
            [ "$1" = 1 ] && echo "  keep   $name"
        else
            removed=$((removed + 1))
            if [ "$1" = 1 ]; then
                echo "  remove $name"
            else
                rm -rf -- "${BACKUP_DIR:?}/$name"
            fi
        fi
    done < <(retention_plan)
    # Interrupted runs: .partial-* older than a day.
    while IFS= read -r name; do
        removed=$((removed + 1))
        if [ "$1" = 1 ]; then echo "  remove $name (interrupted)"; else rm -rf -- "${BACKUP_DIR:?}/$name"; fi
    done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '.partial-*' -mmin +1440 -printf '%f\n')
    if [ "$1" = 1 ]; then
        log "prune (dry run): would keep $kept, remove $removed (daily $KEEP_DAILY, weekly $KEEP_WEEKLY, monthly $KEEP_MONTHLY)"
    else
        log "prune: kept $kept, removed $removed (daily $KEEP_DAILY, weekly $KEEP_WEEKLY, monthly $KEEP_MONTHLY)"
    fi
}

# --- status -------------------------------------------------------------------------------
json_field() {  # json_field <file> <name>: a top-level string or number value
    sed -n "s/^  \"$2\": \"\{0,1\}\([^\",]*\)\"\{0,1\},\{0,1\}$/\1/p" "$1" | awk 'NR == 1'  # reads all: no SIGPIPE
}

write_status() {  # write_status <exit code> <message> [backup dir] [size bytes] [remote]
    local code="$1" message="$2" dir="${3:-}" size="${4:-0}" remote="${5:-}" now success_at success_dir success_size
    mkdir -p "$BACKUP_DIR"
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    success_at=""; success_dir=""; success_size=0
    if [ -f "$STATUS_FILE" ]; then
        success_at="$(json_field "$STATUS_FILE" last_success_at)"
        success_dir="$(json_field "$STATUS_FILE" last_success_dir)"
        success_size="$(json_field "$STATUS_FILE" last_success_size_bytes)"
    fi
    if [ "$code" = 0 ] || [ "$code" = 3 ]; then
        success_at="$now"; success_dir="$dir"; success_size="$size"
    fi
    cat > "$STATUS_FILE.tmp" <<JSON
{
  "last_run_at": "$now",
  "last_exit_code": $code,
  "last_message": "$message",
  "last_success_at": "$success_at",
  "last_success_epoch": $( [ -n "$success_at" ] && date -u -d "$success_at" +%s || echo 0 ),
  "last_success_dir": "$success_dir",
  "last_success_size_bytes": ${success_size:-0},
  "remote": "${remote:-not run}",
  "app_version": "$APP_VERSION"
}
JSON
    chmod 600 "$STATUS_FILE.tmp"
    mv -f "$STATUS_FILE.tmp" "$STATUS_FILE"
}

show_status() {
    [ -f "$STATUS_FILE" ] || die 1 "no backup has run yet ($STATUS_FILE missing)"
    if [ "$LATEST" = 1 ]; then
        local dir
        dir="$(json_field "$STATUS_FILE" last_success_dir)"
        [ -n "$dir" ] && [ -f "$BACKUP_DIR/$dir/manifest.json" ] || die 1 "no successful backup in $BACKUP_DIR"
        echo "$BACKUP_DIR/$dir"
    elif [ "$AGE_SECONDS" = 1 ]; then
        local epoch
        epoch="$(json_field "$STATUS_FILE" last_success_epoch)"
        if [ -z "$epoch" ] || [ "$epoch" = 0 ]; then echo 999999999; else echo $(( $(date +%s) - epoch )); fi
    else
        cat "$STATUS_FILE"
    fi
}

# --- verification -------------------------------------------------------------------------
verify() {  # verify <dir>: 0 or 4
    local dir="$1"
    for f in db.dump.age files.tar.age manifest.json SHA256SUMS; do
        [ -f "$dir/$f" ] || { log "verify: $f missing"; return 4; }
    done
    if ! (cd "$dir" && sha256sum --quiet --strict -c SHA256SUMS >/dev/null 2>&1); then
        log "verify: checksums do not match"
        return 4
    fi
    for f in db.dump.age files.tar.age; do
        if [ "$(head -c 21 "$dir/$f")" != "age-encryption.org/v1" ]; then
            log "verify: $f is not an age file"
            return 4
        fi
    done
    if [ -z "$IDENTITY" ]; then
        log "verify: checksums OK, both files encrypted (give --identity to decrypt and read them)"
        return 0
    fi
    [ -r "$IDENTITY" ] || { log "verify: cannot read the identity file"; return 4; }
    local entries tables expected
    # pg_restore --list reads only the table of contents at the start of the dump; the rest is
    # drained, or age dies of SIGPIPE on a large dump (caught by the large-store smoke test).
    local db_image
    db_image="$(json_field "$dir/manifest.json" db_image)"
    if ! tables="$(age -d -i "$IDENTITY" "$dir/db.dump.age" \
            | { docker run --rm -i --entrypoint pg_restore "$db_image" --list 2>/dev/null; rc=$?; cat > /dev/null; exit "$rc"; } \
            | awk '/ TABLE DATA /{n++} END{print n+0}')"; then
        log "verify: the database dump cannot be decrypted or read"
        return 4
    fi
    if ! entries="$(age -d -i "$IDENTITY" "$dir/files.tar.age" | tar -tf - | awk '/^originals\//{n++} END{print n+0}')"; then
        log "verify: the file archive cannot be decrypted or read"
        return 4
    fi
    expected="$(json_field "$dir/manifest.json" files)"
    if [ "$entries" != "$expected" ]; then
        log "verify: archive has $entries originals, manifest says $expected"
        return 4
    fi
    log "verify: checksums OK; dump readable ($tables tables with data); archive readable ($entries originals)"
}

# --- backup -------------------------------------------------------------------------------
compose() { docker compose -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }
# Shell snippet for the containers: $p = the low-priority prefix (nice, and ionice when present).
low_priority() { printf 'p="nice -n %s"; if command -v ionice >/dev/null 2>&1; then p="ionice -c3 $p"; fi' "$NICENESS"; }
psql_db() { compose exec -T db sh -c 'exec psql -X -q -t -A -U postgres -d "$APP_DB_NAME" -v ON_ERROR_STOP=1' ; }

check_recipients() {
    [ -r "$RECIPIENTS" ] || die 2 "recipients file not readable (BACKUP_AGE_RECIPIENTS); see deployment-operations.md, Backup"
    local count
    count="$(awk '/^age1[0-9a-z]+$/ { k[$0] = 1 } END { print length(k) }' "$RECIPIENTS")"
    if [ "$count" -lt 2 ]; then
        die 2 "the recipients file needs at least two age public keys (administrator and spare), found $count"
    fi
    if ! printf 'check' | age -R "$RECIPIENTS" >/dev/null 2>&1; then
        die 2 "age refuses the recipients file"
    fi
    RECIPIENT_COUNT="$count"
}

# Reads `pg_restore --data-only` text of doc_documents, doc_versions and alembic_version and
# prints "D" per document, "K <storage key>" per version, "R <revision>" per revision.
parse_dump() {
    awk '
        /^COPY public\.[a-z_]+ \(.*\) FROM stdin;$/ {
            table = $2; sub(/^public\./, "", table)
            cols = $0; sub(/^[^(]*\(/, "", cols); sub(/\) FROM stdin;$/, "", cols)
            n = split(cols, names, /, /); keycol = 0
            for (i = 1; i <= n; i++) if (names[i] == "storage_key") keycol = i
            copying = 1; next
        }
        copying && $0 == "\\." { copying = 0; next }
        copying {
            if (table == "doc_documents") print "D"
            else if (table == "doc_versions") { split($0, f, "\t"); print "K " f[keycol] }
            else if (table == "alembic_version") print "R " $1
        }
    '
}

run_backup() {
    need docker; need age "install the Debian package: apt-get install age"; need flock; need sha256sum
    check_backup_dir
    check_recipients
    if [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$BACKUP_DIR"
        chmod 700 "$BACKUP_DIR"
        exec 9>"$BACKUP_DIR/.lock"
        flock -n 9 || die 5 "another backup is running ($BACKUP_DIR/.lock)"
        ops_lock "$PROJECT" || die 5 "a restore, update or rollback of project $PROJECT is running"
    fi

    local running svc
    running="$(compose ps --status running --services 2>/dev/null || true)"
    for svc in db app; do
        if ! printf '%s\n' "$running" | awk -v s="$svc" '$0 == s { found = 1 } END { exit !found }'; then
            [ "$DRY_RUN" = 1 ] || write_status 1 "service $svc is not running"
            die 1 "service $svc is not running (project $PROJECT)"
        fi
    done

    local db_bytes files_bytes estimate free_bytes stamp
    db_bytes="$(echo 'SELECT pg_database_size(current_database());' | psql_db)"
    # Either directory may not exist yet (no upload, or never a held duplicate).
    files_bytes="$(compose exec -T app sh -c 'cd /data/storage && { du -sb originals .batches 2>/dev/null || true; }' \
        | awk '{ s += $1 } END { print s + 0 }')"
    estimate=$((db_bytes + files_bytes))
    local probe="$BACKUP_DIR"
    while [ ! -d "$probe" ]; do probe="$(dirname "$probe")"; done
    free_bytes="$(df -B1 --output=avail "$probe" | tail -n 1 | tr -d ' ')"
    stamp="$(date -u +%Y-%m-%d_%H%M%S)"
    log "plan: backup $stamp, database about $((db_bytes / 1048576)) MB, files $((files_bytes / 1048576)) MB, free $((free_bytes / 1048576)) MB, $RECIPIENT_COUNT recipients, remote: ${REMOTE_CMD:+configured}${REMOTE_CMD:-not configured}"
    if [ $((estimate + MIN_FREE_MB * 1048576)) -gt "$free_bytes" ]; then
        [ "$DRY_RUN" = 1 ] || write_status 6 "not enough disk space"
        die 6 "not enough disk space in BACKUP_DIR: need about $(( (estimate / 1048576) + MIN_FREE_MB )) MB, free $((free_bytes / 1048576)) MB"
    fi
    if [ "$DRY_RUN" = 1 ]; then
        log "dry run: nothing written; retention after the backup:"
        prune 1
        return 0
    fi

    local attempt code=0
    for attempt in 1 2; do
        set +e
        ( backup_once )
        code=$?
        set -e
        [ "$code" = 7 ] && [ "$attempt" = 1 ] || break
        log "retrying once: a new dump without the deleted versions"
        sleep 1  # a new backup directory needs a new second
    done
    return "$code"
}

# One attempt, in a subshell (die ends only the attempt). Exit code as documented above.
backup_once() {
    set -e
    local started partial final info rc listed_file wanted_file stamp
    stamp="$(date -u +%Y-%m-%d_%H%M%S)"
    started="$(date +%s)"
    partial="$BACKUP_DIR/.partial-$stamp"
    final="$BACKUP_DIR/$stamp"
    [ ! -e "$final" ] || die 1 "backup $stamp exists already"
    mkdir "$partial"
    info="$partial/.dumpinfo"
    trap 'rm -rf -- "$partial"' EXIT

    # 1. Database: one snapshot, encrypted on the way; the same stream is read back by
    #    pg_restore to list the storage keys (and proves that the dump can be read).
    log "database dump"
    set +e
    compose exec -T db sh -c "$(low_priority) && exec \$p pg_dump -Fc -U postgres \"\$APP_DB_NAME\"" 2>"$partial/.err" \
        | tee >(compose exec -T db sh -c 'exec pg_restore -f - --data-only -t doc_documents -t doc_versions -t alembic_version' 2>>"$partial/.err" \
                | parse_dump > "$info"; echo "${PIPESTATUS[0]}" > "$partial/.readrc"
                # pg_restore stops reading once it has these tables; the rest of the stream
                # must still be read, or tee fails with a broken pipe on a large database.
                cat > /dev/null) \
        | age -R "$RECIPIENTS" -o "$partial/db.dump.age"
    rc=("${PIPESTATUS[@]}")
    wait
    set -e
    if [ "${rc[0]}" != 0 ] || [ "${rc[1]}" != 0 ] || [ "${rc[2]}" != 0 ] || [ "$(cat "$partial/.readrc" 2>/dev/null)" != 0 ]; then
        write_status 1 "database dump failed"
        # PostgreSQL's own messages (object names and error texts, never row data).
        awk 'NR <= 5 { print "  " $0 }' "$partial/.err" >&2
        die 1 "database dump failed (pg_dump ${rc[0]}, age ${rc[2]}, read back $(cat "$partial/.readrc" 2>/dev/null || echo '?'))"
    fi
    local documents versions revisions
    documents="$(awk '$1 == "D" { n++ } END { print n + 0 }' "$info")"
    versions="$(awk '$1 == "K" { n++ } END { print n + 0 }' "$info")"
    revisions="$(awk '$1 == "R" { printf "%s\"%s\"", (n++ ? ", " : ""), $2 }' "$info")"
    log "database dump: $documents documents, $versions versions"

    # 2. Files: exactly the originals of the versions in the dump, plus .batches/. tar skips a
    #    file that is gone (--ignore-failed-read); the list read back from the archive decides.
    wanted_file="$partial/.wanted"
    listed_file="$partial/.listed"
    awk '$1 == "K" { k = $2; printf "originals/%s/%s/%s\n", substr(k, 1, 2), substr(k, 3, 2), k }' "$info" > "$wanted_file"
    if compose exec -T app sh -c 'test -d /data/storage/.batches'; then
        echo ".batches" >> "$wanted_file"
    fi
    log "file archive"
    set +e
    compose exec -T app sh -c "cd /data/storage && $(low_priority) && exec \$p tar --ignore-failed-read -cf - -T -" \
        < "$wanted_file" 2>"$partial/.tarerr" \
        | tee >(tar -tf - > "$listed_file"; echo "${PIPESTATUS[0]}" > "$partial/.listrc"; cat > /dev/null) \
        | age -R "$RECIPIENTS" -o "$partial/files.tar.age"
    rc=("${PIPESTATUS[@]}")
    wait
    set -e
    if [ "${rc[0]}" != 0 ] || [ "${rc[1]}" != 0 ] || [ "${rc[2]}" != 0 ] || [ "$(cat "$partial/.listrc" 2>/dev/null)" != 0 ]; then
        write_status 1 "file archive failed"
        die 1 "file archive failed (tar ${rc[0]}, age ${rc[2]}, read back $(cat "$partial/.listrc" 2>/dev/null || echo '?'))"
    fi
    local files missing still
    files="$(awk '/^originals\/[^/]+\/[^/]+\/[^/]+$/ { n++ } END { print n + 0 }' "$listed_file")"
    awk 'NR == FNR { have[$0] = 1; next } /^originals\// && !($0 in have) { split($0, p, "/"); print p[4] }' \
        "$listed_file" "$wanted_file" > "$partial/.missing"
    missing="$(awk 'END { print NR }' "$partial/.missing")"
    if [ "$missing" -gt 0 ]; then
        # Version IDs only (random identifiers, never file names), so the operator can look them up.
        { echo "CREATE TEMP TABLE m (k text);"; echo "COPY m FROM STDIN;";
          cat "$partial/.missing"; echo '\.';
          echo "SELECT v.document_id || ' ' || v.id FROM doc_versions v JOIN m ON m.k = v.storage_key ORDER BY 1;"; } \
            | psql_db > "$partial/.still" || die 1 "could not check the missing files in the database"
        still="$(awk 'END { print NR }' "$partial/.still")"
        if [ "$still" != 0 ]; then
            write_status 1 "$still original files missing for existing versions"
            log "versions without their original file (document ID, version ID; first 20):" >&2
            head -n 20 "$partial/.still" | sed 's/^/  /' >&2
            die 1 "$still original files are missing for versions that still exist (storage damaged); see Troubleshooting in deployment-operations.md"
        fi
        write_status 7 "inconsistent: $missing versions deleted during the backup"
        die 7 "inconsistent backup discarded: $missing versions in the dump were deleted during the backup"
    fi
    if [ "$files" != "$versions" ]; then
        write_status 1 "file archive incomplete"
        die 1 "file archive has $files of $versions originals"
    fi

    # 3. Manifest and checksums.
    local db_container db_image db_image_id db_digest
    db_container="$(compose ps -q db)"
    db_image="$(docker inspect -f '{{.Config.Image}}' "$db_container")"
    db_image_id="$(docker inspect -f '{{.Image}}' "$db_container")"
    db_digest="$(docker image inspect -f '{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}' "$db_image_id")"
    {
        echo "{"
        echo "  \"format\": 1,"
        echo "  \"created_at\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\","
        echo "  \"app_version\": \"$APP_VERSION\","
        echo "  \"compose_project\": \"$PROJECT\","
        echo "  \"db_image\": \"$db_image\","
        echo "  \"db_image_id\": \"$db_image_id\","
        echo "  \"db_repo_digest\": \"$db_digest\","
        echo "  \"documents\": $documents,"
        echo "  \"versions\": $versions,"
        echo "  \"files\": $files,"
        echo "  \"recipients\": $RECIPIENT_COUNT,"
        echo "  \"db_dump_bytes\": $(stat -c %s "$partial/db.dump.age"),"
        echo "  \"files_tar_bytes\": $(stat -c %s "$partial/files.tar.age"),"
        echo "  \"schema_revisions\": [$revisions],"
        printf '  "storage_keys": ['
        awk -F/ '/^originals\/[^/]+\/[^/]+\/[^/]+$/ { printf "%s\"%s\"", (n++ ? ", " : ""), $4 }' "$listed_file"
        echo "]"
        echo "}"
    } > "$partial/manifest.json"
    (cd "$partial" && sha256sum db.dump.age files.tar.age manifest.json > SHA256SUMS)
    rm -f "$partial"/.dumpinfo "$partial"/.wanted "$partial"/.listed "$partial"/.listrc "$partial"/.missing "$partial"/.readrc "$partial"/.still "$partial"/.err "$partial"/.tarerr
    chmod 600 "$partial"/*
    if ! verify "$partial" >/dev/null; then
        write_status 4 "verification failed"
        die 4 "the new backup does not verify"
    fi
    mv "$partial" "$final"
    trap - EXIT
    local size duration
    size="$(du -sb "$final" | awk '{ print $1 }')"
    duration=$(( $(date +%s) - started ))
    log "backup $stamp done: $documents documents, $versions versions, $files files, $((size / 1048576)) MB, ${duration} s"

    prune 0

    local remote="not configured" code=0
    if [ -n "$REMOTE_CMD" ]; then
        log "remote copy"
        if sh -c "$REMOTE_CMD" backup "$final" "$BACKUP_DIR" >/dev/null 2>"$BACKUP_DIR/.remote.err"; then
            remote="ok"
        else
            remote="failed"
            code=3
            log "remote copy FAILED (exit code of BACKUP_REMOTE_CMD; its error output is in $BACKUP_DIR/.remote.err)"
        fi
    fi
    write_status "$code" "$( [ "$code" = 0 ] && echo ok || echo 'remote copy failed')" "$stamp" "$size" "$remote"
    log "status written ($STATUS_FILE): exit $code, remote $remote"
    return "$code"
}

case "$COMMAND" in
    run) run_backup ;;
    verify)
        need age "install the Debian package: apt-get install age"; need sha256sum
        [ -d "$TARGET" ] || die 2 "no such backup directory"
        verify "$TARGET" ;;
    prune)
        check_backup_dir
        if [ "$DRY_RUN" = 1 ]; then prune 1; else
            mkdir -p "$BACKUP_DIR"; exec 9>"$BACKUP_DIR/.lock"
            flock -n 9 || die 5 "a backup is running ($BACKUP_DIR/.lock)"
            prune 0
        fi ;;
    status) show_status ;;
esac
