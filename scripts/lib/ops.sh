#!/usr/bin/env bash
# Shared by backup.sh, restore.sh, update.sh and rollback.sh (sourced, never run on its own).
#
# One operations lock per Compose project (ADR-043): a backup, a restore, an update and a
# rollback of the same project never run at the same time. It is a file in BW_LOCK_DIR
# (default /run/lock, else /tmp), world-writable so root (cron) and an operator in the docker
# group share it; held with flock on file descriptor 8 until the script ends. A script started
# by one that holds the lock (update.sh runs backup.sh) inherits it through BW_OPS_LOCK_HELD.
# shellcheck disable=SC2034  # this file only defines functions

ops_lock_file() {  # ops_lock_file <project>
    local dir="${BW_LOCK_DIR:-/run/lock}"
    if [ ! -d "$dir" ] || [ ! -w "$dir" ]; then dir="/tmp"; fi
    printf '%s/baza-wiedzy-ops-%s.lock' "$dir" "$1"
}

ops_lock() {  # ops_lock <project>: 0 locked (or inherited), 1 another operation holds it
    local file old
    file="$(ops_lock_file "$1")"
    if [ "${BW_OPS_LOCK_HELD:-}" = "$file" ]; then return 0; fi
    old="$(umask)"
    umask 000
    exec 8>>"$file"
    umask "$old"
    flock -n 8 || return 1
    export BW_OPS_LOCK_HELD="$file"
}
