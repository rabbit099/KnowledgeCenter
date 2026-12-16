#!/usr/bin/env bash
# Backup and restore measurement on a synthetic corpus (make perf-backup N=<docs>, manual;
# Phase 6 stage B, ADR-041). Synthetic data only; results in perf-results/ (not committed).
#   1. a SOURCE Compose project with the images of make smoke, the corpus of make perf
#      (documents, versions, text, categories, indexed) and a file of random bytes per version
#      (PERF_FILE_KB, default 150 KB median)
#   2. searches of 4 threads for 90 s without a backup, then during scripts/backup.sh
#      (p50/p95 compared), backup time and size
#   3. scripts/restore.sh into a TARGET project: the time to a working installation (RTO)
# Needs about 3 x the file volume of free disk in PERF_WORK_DIR (default: $HOME) and Docker.
# RESTORE_TEST_SKIP_BUILD=1 reuses the images.
set -euo pipefail
cd "$(dirname "$0")/.."

N="${PERF_DOCS:-20000}"
FILE_KB="${PERF_FILE_KB:-150}"
PREFIX="${SMOKE_IMAGE_PREFIX:-local/baza-wiedzy}"
VERSION="${SMOKE_VERSION:-smoke}"
SRC="baza-wiedzy-pb-src"
DST="baza-wiedzy-pb-dst"
TEST_IMAGE="baza-wiedzy-worker:test"
STARTED="$(date +%s)"
step() { echo "==> [$(( $(date +%s) - STARTED )) s] $*"; }
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }

if [ "${RESTORE_TEST_SKIP_BUILD:-0}" != 1 ]; then
    step "Building images"
    docker build --platform linux/amd64 -q -t "$PREFIX-app:$VERSION" -f docker/app/Dockerfile . >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-worker:$VERSION" -f docker/worker/Dockerfile . >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-db:$VERSION" docker/db >/dev/null
    docker build --platform linux/amd64 -q -t "$PREFIX-proxy:$VERSION" docker/caddy >/dev/null
    docker build -q --target test -t "$TEST_IMAGE" -f docker/worker/Dockerfile . >/dev/null
fi

WORK="$(mktemp -d -p "${PERF_WORK_DIR:-$HOME}" bw-perf-backup.XXXXXX)"
mkdir "$WORK/state" && chmod 777 "$WORK/state"  # the runner is the app user; synthetic data
make_env() {
    cat > "$1" <<ENV
APP_NAME=Baza Wiedzy (perf backup)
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
ENV
}
make_env "$WORK/src.env" 91 93 18380 18743
make_env "$WORK/dst.env" 95 97 18480 18843
src() { docker compose -p "$SRC" -f docker-compose.yml --env-file "$WORK/src.env" "$@"; }
dst() { docker compose -p "$DST" -f docker-compose.yml --env-file "$WORK/dst.env" "$@"; }
env_of() { awk -v n="$2" 'index($0, n "=") == 1 { print substr($0, length(n) + 2) }' "$1"; }
# shellcheck disable=SC2317,SC2329  # invoked through trap
cleanup() {
    status=$?
    docker rm -f bw-perf-search >/dev/null 2>&1 || true
    src down -v --remove-orphans >/dev/null 2>&1 || true
    dst down -v --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$WORK"
    exit "$status"
}
trap cleanup EXIT

UV_VOLUMES=(-v baza-wiedzy-test_venv:/venv -v baza-wiedzy-test_uv-cache:/uv-cache)
docker run --rm "${UV_VOLUMES[@]}" -v "$PWD:/src:ro" -w /src -e UV_PROJECT_ENVIRONMENT=/venv \
    -e UV_CACHE_DIR=/uv-cache -e UV_LINK_MODE=copy "$TEST_IMAGE" uv sync --frozen --all-extras --quiet
runner() {  # runner <docker run options...> -- <perf_backup.py arguments...>
    local opts=()
    while [ "$1" != "--" ]; do opts+=("$1"); shift; done
    shift
    docker run "${opts[@]}" --network "${SRC}_backend" "${UV_VOLUMES[@]}" -v "$PWD:/src:ro" \
        -v "$WORK/state:/work" -v "${SRC}_storage:/data/storage" -w /src \
        -e DATABASE_URL="postgresql+psycopg://baza_wiedzy:$(env_of "$WORK/src.env" APP_DB_PASSWORD)@db:5432/baza_wiedzy" \
        -e REDIS_URL="redis://:$(env_of "$WORK/src.env" REDIS_PASSWORD)@redis:6379/0" \
        -e SECRET_KEY="$(env_of "$WORK/src.env" SECRET_KEY)" -e STORAGE_DIR=/data/storage \
        -e PYTHONPATH=/src/src -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
        "$TEST_IMAGE" setpriv --reuid=10001 --regid=10001 --clear-groups \
        /venv/bin/python /src/scripts/perf_backup.py "$@"
}

step "Source project with $N synthetic documents"
src up -d --wait --wait-timeout 180 db redis >/dev/null
src run --rm --no-deps app baza-wiedzy migrate
runner --rm -- generate --docs "$N" --file-kb "$FILE_KB"
src up -d --wait --wait-timeout 180 >/dev/null
docker compose -p "$SRC" -f docker-compose.yml --env-file "$WORK/src.env" exec -T db \
    sh -c 'psql -q -U postgres -d "$APP_DB_NAME" -c "VACUUM ANALYZE"' >/dev/null

mkdir -p "$WORK/keys"
age-keygen -o "$WORK/keys/admin.key" 2>/dev/null
age-keygen -o "$WORK/keys/spare.key" 2>/dev/null
{ age-keygen -y "$WORK/keys/admin.key"; age-keygen -y "$WORK/keys/spare.key"; } > "$WORK/keys/recipients.txt"

step "Searches: 90 s without a backup, then during the backup"
runner -d --name bw-perf-search -- search --seconds 7200 --out /work/searches.txt >/dev/null
sleep 90
T0="$(date +%s.%N)"
BACKUP_DIR="$WORK/backups" BACKUP_AGE_RECIPIENTS="$WORK/keys/recipients.txt" \
    ./scripts/backup.sh --env-file "$WORK/src.env" --project "$SRC"
T1="$(date +%s.%N)"
docker rm -f bw-perf-search >/dev/null
B="$(find "$WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*' | sort | tail -n 1)"
SIZE_MB=$(( $(du -sb "$B" | awk '{ print $1 }') / 1048576 ))

step "Restore into the target project (RTO)"
R0="$(date +%s)"
./scripts/restore.sh "$B" --identity "$WORK/keys/spare.key" --env-file "$WORK/dst.env" --project "$DST"
RTO=$(( $(date +%s) - R0 ))

mkdir -p perf-results
python3 - "$WORK/state/searches.txt" "$T0" "$T1" "$N" "$SIZE_MB" "$RTO" "$B/manifest.json" <<'PY' | tee "perf-results/backup-$N.md"
import json, statistics, sys
path, t0, t1, n, size, rto, manifest = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), *sys.argv[4:]
rows = [tuple(map(float, line.split())) for line in open(path) if line.strip()]
start = rows[0][0]
idle = [ms for at, ms in rows if start + 10 <= at < t0]
busy = [ms for at, ms in rows if t0 <= at <= t1]
def p(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))] if values else float("nan")
m = json.load(open(manifest))
print(f"# Backup and restore, {n} synthetic documents\n")
print(f"- versions {m['versions']}, files {m['files']}, dump {m['db_dump_bytes'] // 1048576} MB, archive {m['files_tar_bytes'] // 1048576} MB, backup {size} MB")
print(f"- backup time {t1 - t0:.0f} s; restore to /ready (RTO) {rto} s")
print(f"- searches without a backup: {len(idle)}, p50 {p(idle, .5):.0f} ms, p95 {p(idle, .95):.0f} ms")
print(f"- searches during the backup: {len(busy)}, p50 {p(busy, .5):.0f} ms, p95 {p(busy, .95):.0f} ms")
PY
step "Done (results in perf-results/backup-$N.md)"
