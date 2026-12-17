#!/usr/bin/env bash
# Smoke test of the PRODUCTION Compose file with freshly built images (make smoke, CI).
#   1. build app, worker, db, proxy for linux/amd64 and tag them as <prefix>-<name>:<version>
#   2. start docker-compose.yml in a separate Compose project with generated secrets
#   3. run `baza-wiedzy migrate`
#   4. require /ready to answer HTTP 200 with database, redis, schema, worker and ocr-worker
#      all "ok", and the Docker healthcheck of worker and ocr-worker to be "healthy";
#      check the network isolation: the worker reaches db and redis, nothing outside
#   5. create the break-glass admin (generated password, --password-stdin) and, through the
#      proxy: refuse a wrong password, log in, open the admin panel, upload a small TXT file
#      and a small text PDF and an image-only scan (OCR) and wait until the worker has
#      processed them ("ready"; the scan's word is found by search, its text not logged), publish
#      the TXT, find it through the search page, download it (content and safe headers),
#      upload a second version of it (not searched until published), publish version 2 and
#      wait until search finds only its text (search.refresh_document in the worker),
#      create a category, assign it to the TXT, find it with the category filter and facet,
#      the preview of the PDF (rendered by the worker, page image with private headers, one
#      audit entry, no file name in the logs),
#      upload version 3 and delete it permanently (404, file gone from the disk, one audit
#      entry without title or file name, search-check clean, file name in no log),
#      send a unique "search phrase" to the search page and in
#      the query string, Referer and HX-Current-URL and require that it appears in no
#      container log (proxy, app, worker, db; ADR-025), log out
# Everything (containers, volumes, the temporary env file) is removed at the end.
# Ports: SMOKE_HTTP_PORT / SMOKE_HTTPS_PORT (default 18080 / 18443), so a running dev stack
# on 80/443 is not disturbed. SMOKE_KEEP=1 leaves a passing stack running (for measurements)
# and prints the command that removes it.
set -euo pipefail
# With pipefail, never `producer | grep -q`: grep stops at the first match, the producer gets
# SIGPIPE and the pipeline fails although it matched (a false "missing", or a leak not seen).
# Such checks use `grep ... >/dev/null`, which reads the whole input.

cd "$(dirname "$0")/.."
PREFIX="${SMOKE_IMAGE_PREFIX:-local/baza-wiedzy}"
VERSION="${SMOKE_VERSION:-smoke}"
HTTPS_PORT="${SMOKE_HTTPS_PORT:-18443}"
HTTP_PORT="${SMOKE_HTTP_PORT:-18080}"
PROJECT="baza-wiedzy-smoke"
SKIP_BUILD="${SMOKE_SKIP_BUILD:-0}"

for tool in age age-keygen flock; do  # the backup step (ADR-041)
    command -v "$tool" >/dev/null 2>&1 || { echo "$tool is not installed (Debian/Ubuntu: apt-get install age util-linux)."; exit 1; }
done

secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }

if [ "$SKIP_BUILD" != "1" ]; then
    echo "==> Building images ($PREFIX-*:$VERSION, linux/amd64)"
    docker build --platform linux/amd64 -q -t "$PREFIX-app:$VERSION" -f docker/app/Dockerfile .
    docker build --platform linux/amd64 -q -t "$PREFIX-worker:$VERSION" -f docker/worker/Dockerfile .
    docker build --platform linux/amd64 -q -t "$PREFIX-db:$VERSION" docker/db
    docker build --platform linux/amd64 -q -t "$PREFIX-proxy:$VERSION" docker/caddy
fi

ENV_FILE="$(mktemp)"
cat > "$ENV_FILE" <<ENV
APP_NAME=Baza Wiedzy (smoke)
APP_VERSION=$VERSION
IMAGE_PREFIX=$PREFIX
PUBLIC_HOSTNAME=localhost
TLS_MODE=internal
HTTP_PORT=$HTTP_PORT
HTTPS_PORT=$HTTPS_PORT
DOCKER_SUBNET=${SMOKE_SUBNET:-172.30.71.0/24}
BACKEND_SUBNET=${SMOKE_BACKEND_SUBNET:-172.30.73.0/24}
PROXY_IP=${SMOKE_PROXY_IP:-172.30.71.10}
SECRET_KEY=$(secret)
POSTGRES_PASSWORD=$(secret)
APP_DB_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
DB_MEMORY_LIMIT=1g
POSTGRES_MAX_CONNECTIONS=20
# Small upload limits, so that the limits of the proxy and of the application can be hit.
MAX_UPLOAD_MB=2
UPLOAD_MAX_TOTAL_MB=3
MAX_REQUEST_MB=4
# OCR on hold above one scanned page, so that "Uruchom OCR" can be tested with two pages.
OCR_AUTO_MAX_PAGES=1
ENV

compose() { docker compose -p "$PROJECT" -f docker-compose.yml --env-file "$ENV_FILE" "$@"; }

# shellcheck disable=SC2317,SC2329  # invoked through trap
cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "==> FAILED; state and logs:"
        compose ps -a || true
        compose logs --no-color --tail 50 || true
    fi
    [ -z "${BK_WORK:-}" ] || rm -rf "$BK_WORK"  # synthetic backup keys and backups
    if [ "${SMOKE_KEEP:-0}" = "1" ] && [ "$status" -eq 0 ]; then
        echo "==> SMOKE_KEEP=1: the stack keeps running for inspection. Remove it with:"
        echo "    docker compose -p $PROJECT -f docker-compose.yml --env-file $ENV_FILE down -v && rm -f $ENV_FILE"
        exit 0
    fi
    compose down -v --remove-orphans >/dev/null 2>&1 || true
    rm -f "$ENV_FILE"
    exit "$status"
}
trap cleanup EXIT

echo "==> Starting the production stack (project $PROJECT)"
compose up -d --wait --wait-timeout 120 db redis
compose up -d
echo "==> Migrating"
compose run --rm app baza-wiedzy migrate

echo "==> Waiting for /ready (https://localhost:$HTTPS_PORT/ready)"
body=""
for _ in $(seq 60); do
    body="$(curl -sk --max-time 5 "https://localhost:$HTTPS_PORT/ready" || true)"
    if python3 - "$body" <<'PY'
import json, sys
try:
    data = json.loads(sys.argv[1])
except ValueError:
    sys.exit(1)
expected = {"database": "ok", "redis": "ok", "schema": "ok", "worker": "ok", "ocr-worker": "ok"}
sys.exit(0 if data.get("status") == "ok" and data.get("checks") == expected else 1)
PY
    then
        echo "$body"
        echo "==> /ready reports 5 x ok"
        ready=1
        break
    fi
    sleep 2
done
if [ "${ready:-0}" != "1" ]; then
    echo "Last /ready answer: ${body:-<none>}"
    exit 1
fi

echo "==> Healthcheck of worker and ocr-worker (own heartbeat)"
for service in worker ocr-worker; do
    health=""
    for _ in $(seq 60); do
        health="$(docker inspect --format '{{.State.Health.Status}}' "$(compose ps -q "$service")")"
        [ "$health" = "healthy" ] && break
        sleep 2
    done
    [ "$health" = "healthy" ] || { echo "FAILED: $service is \"$health\", not healthy"; exit 1; }
    echo "    $service: healthy"
done
# The check is per container: a stopped ocr-worker turns /ready to 503 while worker stays ok.
compose stop ocr-worker >/dev/null
stopped="$(curl -sk --max-time 5 -o /dev/null -w '%{http_code}' "https://localhost:$HTTPS_PORT/ready" || true)"
for _ in $(seq 40); do  # its key disappears at a clean stop; at the latest after 60 s (TTL)
    [ "$stopped" = "503" ] && break
    sleep 2
    stopped="$(curl -sk --max-time 5 -o /dev/null -w '%{http_code}' "https://localhost:$HTTPS_PORT/ready" || true)"
done
[ "$stopped" = "503" ] || { echo "FAILED: /ready is $stopped with ocr-worker stopped, expected 503"; exit 1; }
compose start ocr-worker >/dev/null
echo "    ocr-worker stopped: /ready 503 (ocr-worker: no heartbeat); started again"

echo "==> Network isolation (ADR-024)"
# Worker: database and Redis reachable, nothing outside (TCP to public addresses, DNS of
# public names). App: database and Redis reachable; outbound only reported (AD needs it,
# but CI or an offline server may have no internet at all).
probe() {  # probe <service>: prints one line "name=yes|no" per target
    compose exec -T "$1" python - <<'PY'
import socket
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
        return "yes"
    except OSError:
        return "no"
def dns(name):
    try:
        socket.getaddrinfo(name, 443)
        return "yes"
    except OSError:
        return "no"
print(f"db={tcp('db', 5432)} redis={tcp('redis', 6379)} "
      f"internet_ip={tcp('1.1.1.1', 443)} internet_ip2={tcp('8.8.8.8', 53)} "
      f"internet_dns={dns('example.com')}")
PY
}
WORKER_NET="$(probe worker)"
OCR_NET="$(probe ocr-worker)"
APP_NET="$(probe app)"
echo "    worker:     $WORKER_NET"
echo "    ocr-worker: $OCR_NET"
echo "    app:        $APP_NET"
for net in "$WORKER_NET" "$OCR_NET"; do
    case "$net" in
        "db=yes redis=yes internet_ip=no internet_ip2=no internet_dns=no") ;;
        *) echo "FAILED: worker and ocr-worker must reach db and redis and nothing outside"; exit 1 ;;
    esac
done
case "$APP_NET" in
    "db=yes redis=yes"*) ;;
    *) echo "FAILED: the app must reach db and redis"; exit 1 ;;
esac

echo "==> Images: no HTML selector libraries in app; soupsieve >= 4.0 in worker (GHSA-mmhr-3c5m-f64f)"
compose exec -T app python -c "import importlib.util as u, sys; sys.exit(any(u.find_spec(m) for m in ('bs4', 'soupsieve')))" \
    || { echo "FAILED: the app image contains bs4 or soupsieve (they belong to the worker extra only)"; exit 1; }
SOUPSIEVE="$(compose exec -T worker python -c "import importlib.metadata as m; print(m.version('soupsieve'))")"
case "$SOUPSIEVE" in
    [4-9].*|[1-9][0-9].*) echo "    app: no bs4/soupsieve; worker: soupsieve $SOUPSIEVE" ;;
    *) echo "FAILED: the worker image has soupsieve $SOUPSIEVE (needs >= 4.0.0)"; exit 1 ;;
esac
TESSERACT="$(compose exec -T worker tesseract --version 2>&1 | head -n 1)"
LANGS="$(compose exec -T worker tesseract --list-langs 2>&1 | tr '\n' ' ')"
case "$TESSERACT $LANGS" in
    "tesseract 5."*" eng"*" osd"*" pol"*) echo "    worker: $TESSERACT, languages: eng osd pol" ;;
    *) echo "FAILED: unexpected Tesseract in the worker image: $TESSERACT / $LANGS"; exit 1 ;;
esac
if compose exec -T worker sh -c 'command -v gs' >/dev/null 2>&1; then
    echo "FAILED: Ghostscript is in the worker image (not needed, AGPL; ADR-031)"; exit 1
fi
echo "    worker: no Ghostscript"

echo "==> Login through the proxy"
BASE="https://localhost:$HTTPS_PORT"
ADMIN_PASSWORD="$(secret)"
JAR="$(mktemp)"
printf '%s\n' "$ADMIN_PASSWORD" | compose exec -T app baza-wiedzy create-admin smoke-admin --password-stdin
token() { curl -sk -c "$JAR" -b "$JAR" "$BASE$1" | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' | head -n 1; }
status() { curl -sk -o /dev/null -w '%{http_code}' -c "$JAR" -b "$JAR" "$@"; }
expect() {  # expect <label> <wanted> <got>
    if [ "$3" != "$2" ]; then echo "FAILED: $1: expected HTTP $2, got $3"; rm -f "$JAR"; exit 1; fi
    echo "    $1: HTTP $3"
}
expect "admin panel without a session" 303 "$(status "$BASE/admin/users")"
expect "wrong password" 401 "$(status -X POST "$BASE/login" --data-urlencode username=smoke-admin \
    --data-urlencode password=wrong-password --data-urlencode "csrf_token=$(token /login)")"
expect "login" 303 "$(status -X POST "$BASE/login" --data-urlencode username=smoke-admin \
    --data-urlencode "password=$ADMIN_PASSWORD" --data-urlencode "csrf_token=$(token /login)")"
expect "admin panel" 200 "$(status "$BASE/admin/users")"
expect "audit log" 200 "$(status "$BASE/admin/audit")"
upload_and_wait() {  # upload_and_wait <file> <name> <content type>
    local headers doc_path fragment processed=""
    headers="$(mktemp)"
    expect "upload $2" 204 "$(status -D "$headers" -X POST "$BASE/documents/upload" \
        -H "HX-Request: true" -H "X-CSRF-Token: $(token /documents/upload)" \
        -F "file=@$1;filename=$2;type=$3")"
    doc_path="$(sed -n 's/^[Hh][Xx]-[Rr]edirect: \([^?[:space:]]*\).*/\1/p' "$headers")"
    rm -f "$headers"
    if [ -z "$doc_path" ]; then echo "FAILED: no HX-Redirect after the upload"; rm -f "$JAR"; exit 1; fi
    for _ in $(seq 60); do
        fragment="$(curl -sk -c "$JAR" -b "$JAR" -H "HX-Request: true" "$BASE$doc_path/status")"
        case "$fragment" in
            *badge-done*) processed="done"; break ;;
            *badge-failed*) processed=failed; break ;;
        esac
        sleep 2
    done
    if [ "$processed" != "done" ]; then
        echo "FAILED: $2 is not \"ready\" (state: ${processed:-still waiting})"
        rm -f "$JAR"; exit 1
    fi
    echo "    $2: ready"
    LAST_DOC="$doc_path"
    local version
    version="$(printf '%s' "$fragment" | sed -n 's|.*/ingestion/versions/\([0-9a-f-]*\)/parts.*|\1|p' | head -n 1)"
    expect "extracted parts of $2" 200 "$(status "$BASE/ingestion/versions/$version/parts")"
}

echo "==> Upload a small TXT and a small text PDF, wait until both are processed"
SAMPLE_TXT="$(mktemp)"
SAMPLE_PDF="$(mktemp)"
printf 'Test dymny: zażółć gęślą jaźń. Przegląd urządzeń w spółdzielni mieszkaniowej.\n' > "$SAMPLE_TXT"
# A one-page PDF with a text layer (standard font, ASCII), written without any library.
python3 - "$SAMPLE_PDF" <<'PY'
import sys
stream = b"BT /F1 18 Tf 72 720 Td (Smoke test PDF with a text layer) Tj ET"
objects = [
    b"<< /Type /Catalog /Pages 2 0 R >>",
    b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
    b"/Resources << /Font << /F1 5 0 R >> >> >>",
    b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
]
out, offsets = bytearray(b"%PDF-1.4\n"), []
for number, body in enumerate(objects, start=1):
    offsets.append(len(out))
    out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
xref = len(out)
out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
open(sys.argv[1], "wb").write(out)
PY
upload_and_wait "$SAMPLE_PDF" smoke.pdf application/pdf
PDF_DOC="$LAST_DOC"

echo "==> Page preview of the PDF (ADR-039): rendered by the worker, served with private headers"
PREVIEW=""
for _ in $(seq 60); do
    PREVIEW="$(curl -sk -c "$JAR" -b "$JAR" "$BASE$PDF_DOC" | sed -n 's|.*href="\(/documents/[0-9a-f-]*/versions/[0-9a-f-]*/preview\)".*|\1|p' | head -n 1)"
    [ -n "$PREVIEW" ] && break
    sleep 2
done
[ -n "$PREVIEW" ] || { echo "FAILED: the preview of the PDF is not ready after 2 minutes"; exit 1; }
expect "preview page" 200 "$(status "$BASE$PREVIEW")"
expect "next preview page (navigation, not audited)" 200 "$(status "$BASE$PREVIEW?page=1")"
IMAGE_HEADERS="$(mktemp)"
IMAGE="$(mktemp)"
expect "preview image of page 1" 200 "$(curl -sk -c "$JAR" -b "$JAR" -D "$IMAGE_HEADERS" -o "$IMAGE" -w '%{http_code}' "$BASE$PREVIEW/1")"
for wanted in "content-type: image/webp" "cache-control: private, no-store" "x-content-type-options: nosniff"; do
    tr -d '\r' < "$IMAGE_HEADERS" | grep -i "^$wanted\$" >/dev/null || { echo "FAILED: preview header missing: $wanted"; exit 1; }
done
[ "$(head -c 4 "$IMAGE")" = "RIFF" ] || { echo "FAILED: the preview page is not a WebP image"; exit 1; }
expect "preview page beyond the last" 404 "$(status "$BASE$PREVIEW/99")"
rm -f "$IMAGE_HEADERS" "$IMAGE"
OPENED="$(compose exec -T db psql -U postgres -d "${APP_DB_NAME:-baza_wiedzy}" -tAc "SELECT count(*) FROM audit_log WHERE action = 'document.preview' AND entity_id = '${PDF_DOC#/documents/}'" | tr -d '[:space:]')"
[ "$OPENED" = "1" ] || { echo "FAILED: expected one audit entry document.preview, found $OPENED"; exit 1; }
if compose logs --no-color proxy app worker 2>&1 | grep -F "smoke.pdf" >/dev/null; then
    echo "FAILED: the file name of the PDF appears in a container log"; exit 1
fi
echo "    headers private, no-store, nosniff; one document.preview in the audit; no file name in logs"

echo "==> OCR: a scanned PDF (image only, made in the worker image) is recognised"
SAMPLE_SCAN="$(mktemp)"
compose exec -T worker python - > "$SAMPLE_SCAN" <<'PY'
import io, sys
from PIL import Image, ImageDraw, ImageFont
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 34)
image = Image.new("L", (1654, 2339), 255)
draw = ImageDraw.Draw(image)
for i, line in enumerate(["Protokół odbioru urządzeń chłodniczych", "Skanowany dokument testowy"]):
    draw.text((160, 220 + i * 75), line, fill=0, font=font)
out = io.BytesIO()
image.save(out, "PDF", resolution=200)
sys.stdout.buffer.write(out.getvalue())
PY
upload_and_wait "$SAMPLE_SCAN" skan.pdf application/pdf
SCAN_DOC="$LAST_DOC"
rm -f "$SAMPLE_SCAN"
page="$(curl -sk -c "$JAR" -b "$JAR" "$BASE/search?q=ch%C5%82odniczych")"
case "$page" in
    *"href=\"$SCAN_DOC\""*) echo "    search for a word of the scan: found" ;;
    *) echo "FAILED: search does not find the word recognised by OCR"; exit 1 ;;
esac
case "$page" in
    *"badge-ocr"*"tekst z OCR"*) echo "    search result: labelled \"tekst z OCR\"" ;;
    *) echo "FAILED: the search result does not say \"tekst z OCR\""; exit 1 ;;
esac
case "$(curl -sk -c "$JAR" -b "$JAR" "$BASE$SCAN_DOC")" in
    *"tekst z OCR"*) echo "    document page: \"tekst z OCR\"" ;;
    *) echo "FAILED: the document page does not say \"tekst z OCR\""; exit 1 ;;
esac
if compose logs --no-color worker ocr-worker 2>&1 | grep -i "odbioru\|chłodniczych" >/dev/null; then
    echo "FAILED: recognised text appears in the worker or ocr-worker log"; exit 1
fi
echo "    worker and ocr-worker logs: no recognised text"
compose logs --no-color ocr-worker 2>&1 | grep "ocr: done version=" >/dev/null \
    || { echo "FAILED: the OCR did not run in ocr-worker"; exit 1; }
if compose logs --no-color worker 2>&1 | grep "ocr: done version=" >/dev/null; then
    echo "FAILED: OCR ran in the ordinary worker (it must only consume the queue ingestion)"; exit 1
fi
echo "    OCR ran in ocr-worker, not in worker"

echo "==> OCR: two scanned pages wait on hold (OCR_AUTO_MAX_PAGES=1) until \"Uruchom OCR\""
SAMPLE_SCAN="$(mktemp)"
compose exec -T worker python - > "$SAMPLE_SCAN" <<'PY'
import io, sys
from PIL import Image, ImageDraw, ImageFont
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 34)
pages = []
for text in ("Wstrzymany skan strona pierwsza", "Wstrzymany skan strona druga"):
    image = Image.new("L", (1654, 2339), 255)
    ImageDraw.Draw(image).text((160, 220), text, fill=0, font=font)
    pages.append(image)
out = io.BytesIO()
pages[0].save(out, "PDF", resolution=200, save_all=True, append_images=pages[1:])
sys.stdout.buffer.write(out.getvalue())
PY
HEADERS="$(mktemp)"
expect "upload of a two-page scan" 204 "$(status -D "$HEADERS" -X POST "$BASE/documents/upload" \
    -H "HX-Request: true" -H "X-CSRF-Token: $(token /documents/upload)" \
    -F "file=@$SAMPLE_SCAN;filename=duzy-skan.pdf;type=application/pdf")"
HOLD_DOC="$(sed -n 's/^[Hh][Xx]-[Rr]edirect: \([^?[:space:]]*\).*/\1/p' "$HEADERS")"
rm -f "$SAMPLE_SCAN" "$HEADERS"
fragment=""
for _ in $(seq 60); do
    fragment="$(curl -sk -c "$JAR" -b "$JAR" -H "HX-Request: true" "$BASE$HOLD_DOC/status")"
    case "$fragment" in *"OCR wstrzymany"*) break ;; esac
    sleep 2
done
case "$fragment" in
    *"OCR wstrzymany"*"Uruchom OCR"*) echo "    status: \"OCR wstrzymany (duży dokument)\" with \"Uruchom OCR\"" ;;
    *) echo "FAILED: a two-page scan is not on hold"; exit 1 ;;
esac
HOLD_VERSION="$(printf '%s' "$fragment" | sed -n 's|.*/ingestion/versions/\([0-9a-f-]*\)/ocr".*|\1|p' | head -n 1)"
expect "Uruchom OCR" 303 "$(status -X POST "$BASE/ingestion/versions/$HOLD_VERSION/ocr" \
    --data-urlencode "csrf_token=$(token "$HOLD_DOC")")"
processed=""
for _ in $(seq 60); do
    case "$(curl -sk -c "$JAR" -b "$JAR" -H "HX-Request: true" "$BASE$HOLD_DOC/status")" in
        *badge-done*) processed="done"; break ;;
    esac
    sleep 2
done
[ "$processed" = "done" ] || { echo "FAILED: OCR started with the button did not finish"; exit 1; }
echo "    after \"Uruchom OCR\": ready"

echo "==> Several files in one form without JavaScript (token as the first field), limits"
MULTI_A="$(mktemp)"; MULTI_B="$(mktemp)"; BIG="$(mktemp)"; HUGE="$(mktemp)"; HEADERS="$(mktemp)"
printf 'Pierwszy plik z wielu: umowa najmu.\n' > "$MULTI_A"
printf 'Drugi plik z wielu: protokół.\n' > "$MULTI_B"
TOKEN="$(token /documents/upload)"
expect "two files, plain form" 303 "$(status -D "$HEADERS" -X POST "$BASE/documents/upload" \
    -F "csrf_token=$TOKEN" -F "files=@$MULTI_A;filename=smoke-a.txt;type=text/plain" \
    -F "files=@$MULTI_B;filename=smoke-b.txt;type=text/plain")"
BATCH="$(sed -n 's/^[Ll]ocation: \(\/documents?batch=[0-9a-f]*\).*/\1/p' "$HEADERS" | tr -d '\r')"
case "$(curl -sk -c "$JAR" -b "$JAR" "$BASE$BATCH")" in
    *"Wgrano: 2"*) echo "    result table: Wgrano: 2" ;;
    *) echo "FAILED: no result table with \"Wgrano: 2\" after a plain multi-file form"; exit 1 ;;
esac
expect "plain form with the token after the files" 403 "$(status -X POST "$BASE/documents/upload" \
    -F "files=@$MULTI_A;filename=smoke-c.txt;type=text/plain" -F "csrf_token=$TOKEN")"
head -c $((3 * 1024 * 1024 + 300 * 1024)) /dev/zero | tr '\0' 'a' > "$BIG"   # 3.3 MB: app limit 3
page="$(curl -sk -c "$JAR" -b "$JAR" -w '%{http_code}' -X POST "$BASE/documents/upload" \
    -H "HX-Request: true" -H "X-CSRF-Token: $TOKEN" -F "files=@$BIG;filename=big.txt")"
case "$page" in
    *"razem większe niż dozwolony rozmiar (3 MB)"*413) echo "    3.3 MB form: refused by the application with a message (413)" ;;
    *) echo "FAILED: a form above UPLOAD_MAX_TOTAL_MB is not refused readably"; exit 1 ;;
esac
head -c $((5 * 1024 * 1024)) /dev/zero | tr '\0' 'a' > "$HUGE"   # 5 MB: proxy limit 4 (MiB)
# Above MAX_REQUEST_MB the proxy refuses: with Content-Length at once, before the application
# (Caddyfile, @too_large), without it when the body passes the limit. A client still sending may
# see the connection closed instead of the page (curl 92 HTTP/2 stream, 55/56 send/receive), so
# that is accepted, but only together with the proof that the proxy refused this request (a 413
# in its log), that nothing was stored (documents, upload batches) and that the next request works.
proxy_413s() { compose logs --no-color proxy 2>/dev/null | awk '/"uri":"\/documents\/upload/ && /"status":413/ {n++} END {print n+0}'; }
doc_count() { compose exec -T db psql -U postgres -d "${APP_DB_NAME:-baza_wiedzy}" -tAc 'SELECT count(*) FROM doc_documents'; }
batch_count() { compose exec -T app sh -c 'ls -1 /data/storage/.batches 2>/dev/null | wc -l'; }
oversized() {  # oversized <label> <curl options...>
    local label="$1" logged docs batches page rc outcome; shift
    logged="$(proxy_413s)"; docs="$(doc_count)"; batches="$(batch_count)"
    if page="$(curl -sk -c "$JAR" -b "$JAR" -w '%{http_code}' "$@" -X POST "$BASE/documents/upload" \
        -H "X-CSRF-Token: $TOKEN" -F "files=@$HUGE;filename=huge.txt")"; then rc=0; else rc=$?; fi
    case "$rc:$page" in
        0:*"Za duże żądanie"*413) outcome="the proxy's page (413)" ;;
        92:*|55:*|56:*) outcome="connection closed by the proxy (curl exit $rc)" ;;
        *) echo "FAILED: $label: neither the proxy's 413 page nor a closed connection (curl exit $rc): ${page: -80}"; exit 1 ;;
    esac
    for _ in $(seq 20); do [ "$(proxy_413s)" -gt "$logged" ] && break; sleep 0.5; done
    [ "$(proxy_413s)" -gt "$logged" ] || { echo "FAILED: $label: no 413 for the upload in the proxy log"; exit 1; }
    [ "$(doc_count)" = "$docs" ] || { echo "FAILED: $label: a document was stored ($docs -> $(doc_count))"; exit 1; }
    [ "$(batch_count)" = "$batches" ] || { echo "FAILED: $label: an upload batch was stored"; exit 1; }
    expect "$label, then /ready" 200 "$(status "$BASE/ready")"
    echo "    $label: $outcome; 413 in the proxy log, no document, no batch"
}
oversized "5 MB form with Content-Length (HTTP/2)" --http2
oversized "5 MB form with Content-Length (HTTP/1.1, no Expect: like a browser)" --http1.1 -H "Expect:"
oversized "5 MB form without Content-Length (HTTP/1.1 chunked)" --http1.1 -H "Transfer-Encoding: chunked"
rm -f "$MULTI_A" "$MULTI_B" "$BIG" "$HUGE" "$HEADERS"
upload_and_wait "$SAMPLE_TXT" "smoke Łódź.txt" text/plain
TXT_DOC="$LAST_DOC"

echo "==> Publish the TXT and download it (headers of a safe download)"
expect "publish" 303 "$(status -X POST "$BASE$TXT_DOC/lifecycle" --data-urlencode action=publish \
    --data-urlencode expected=draft --data-urlencode "csrf_token=$(token "$TXT_DOC")")"
DOWNLOAD="$(mktemp)"
HEADERS="$(mktemp)"
expect "download" 200 "$(curl -sk -c "$JAR" -b "$JAR" -D "$HEADERS" -o "$DOWNLOAD" \
    -w '%{http_code}' "$BASE$TXT_DOC/download")"
cmp -s "$DOWNLOAD" "$SAMPLE_TXT" || { echo "FAILED: the downloaded file differs from the upload"; exit 1; }
for wanted in "content-type: application/octet-stream" "x-content-type-options: nosniff" \
    "content-disposition: attachment; filename=\"smoke Lodz.txt\"; filename\*=UTF-8''smoke%20%C5%81%C3%B3d%C5%BA.txt" \
    "content-security-policy: default-src 'none'; sandbox"; do
    tr -d '\r' < "$HEADERS" | grep -i "^$wanted\$" >/dev/null || { echo "FAILED: download header missing: $wanted"; exit 1; }
done
echo "    download headers: ok"
# Search finds the published TXT through the proxy: an inflected form (Polish dictionary) and
# a query without diacritics (simple_unaccent).
for query in "urz%C4%85dzenie" "spoldzielni"; do
    page="$(curl -sk -c "$JAR" -b "$JAR" "$BASE/search?q=$query")"
    case "$page" in
        *"href=\"$TXT_DOC\""*) echo "    search $query: found" ;;
        *) echo "FAILED: search for $query does not find the published TXT; index state:"
           compose exec -T app baza-wiedzy search-check || true
           exit 1 ;;
    esac
done
rm -f "$SAMPLE_TXT" "$SAMPLE_PDF" "$DOWNLOAD"

echo "==> New version of the published TXT: readers keep version 1 until version 2 is published"
SAMPLE_V2="$(mktemp)"
printf 'Protokół odbioru klimatyzatorów w magazynie numer dwa.\n' > "$SAMPLE_V2"
# The CSRF token must be the first multipart field (curl keeps the order of -F).
expect "upload version 2" 303 "$(status -X POST "$BASE$TXT_DOC/versions" \
    -F "csrf_token=$(token "$TXT_DOC")" -F "note=smoke" -F "file=@$SAMPLE_V2;filename=v2.txt;type=text/plain")"
rm -f "$SAMPLE_V2"
V2=""
for _ in $(seq 60); do
    fragment="$(curl -sk -c "$JAR" -b "$JAR" -H "HX-Request: true" "$BASE$TXT_DOC/status")"
    case "$fragment" in
        *badge-done*) V2="$(printf '%s' "$fragment" | sed -n 's|.*/ingestion/versions/\([0-9a-f-]*\)/parts.*|\1|p' | head -n 1)"; break ;;
        *badge-failed*) echo "FAILED: version 2 was not processed"; exit 1 ;;
    esac
    sleep 2
done
[ -n "$V2" ] || { echo "FAILED: version 2 is not \"ready\""; exit 1; }
search_has() {  # search_has <query> -> 0 when the TXT document is in the results
    case "$(curl -sk -c "$JAR" -b "$JAR" "$BASE/search?q=$1")" in
        *"href=\"$TXT_DOC\""*) return 0 ;;
        *) return 1 ;;
    esac
}
search_has spoldzielni || { echo "FAILED: the published version 1 is no longer found"; exit 1; }
search_has klimatyzator && { echo "FAILED: the unpublished version 2 is found"; exit 1; }
echo "    version 2 ready, not yet searched; version 1 still found"
expect "publish version 2" 303 "$(status -X POST "$BASE$TXT_DOC/lifecycle" \
    --data-urlencode action=publish_version --data-urlencode expected=published \
    --data-urlencode "version=$V2" --data-urlencode "csrf_token=$(token "$TXT_DOC")")"
switched=""
for _ in $(seq 30); do  # the worker re-indexes the document (search.refresh_document)
    if search_has klimatyzator && ! search_has spoldzielni; then switched=yes; break; fi
    sleep 2
done
if [ -z "$switched" ]; then
    echo "FAILED: after publishing version 2 search does not show it alone; index state:"
    compose exec -T app baza-wiedzy search-check || true
    exit 1
fi
echo "    search: version 2 found, version 1 no longer"
if compose exec -T app baza-wiedzy search-check >/dev/null 2>&1; then
    echo "    search-check: index consistent"
else
    echo "FAILED: search-check reports differences after publishing version 2:"
    compose exec -T app baza-wiedzy search-check || true
    exit 1
fi

echo "==> Category: created in the admin panel, assigned to the TXT, search filter and facet"
expect "create a category" 303 "$(status -X POST "$BASE/admin/categories" \
    --data-urlencode "name=Smoke Kategoria" --data-urlencode "csrf_token=$(token /admin/categories)")"
expect "the same name in other letters" 422 "$(status -X POST "$BASE/admin/categories" \
    --data-urlencode "name=SMOKE kategória" --data-urlencode "csrf_token=$(token /admin/categories)")"
CATEGORY="$(curl -sk -c "$JAR" -b "$JAR" "$BASE/admin/categories" \
    | sed -n 's/.*id="name-\([0-9a-f-]\{36\}\)".*value="Smoke Kategoria".*/\1/p' | head -n 1)"
[ -n "$CATEGORY" ] || { echo "FAILED: the new category is not listed"; exit 1; }
TITLE="$(curl -sk -c "$JAR" -b "$JAR" "$BASE$TXT_DOC" | sed -n 's/.*name="title"[^>]* value="\([^"]*\)".*/\1/p' | head -n 1)"
[ -n "$TITLE" ] || { echo "FAILED: no title field on the document page"; exit 1; }
expect "assign the category" 303 "$(status -X POST "$BASE$TXT_DOC/metadata" \
    --data-urlencode "title=$TITLE" --data-urlencode categories_form=1 \
    --data-urlencode "category=$CATEGORY" --data-urlencode "csrf_token=$(token "$TXT_DOC")")"
page="$(curl -sk -c "$JAR" -b "$JAR" "$BASE/search?q=klimatyzator&category=$CATEGORY")"
case "$page" in
    *"href=\"$TXT_DOC\""*"badge-category\">Smoke Kategoria"*) echo "    filter by the category: found, labelled" ;;
    *) echo "FAILED: the category filter does not find the TXT with its label"; exit 1 ;;
esac
case "$page" in
    *'class="facet"'*"Smoke Kategoria (1)"*) echo "    facet: Smoke Kategoria (1)" ;;
    *) echo "FAILED: the facet does not count the category"; exit 1 ;;
esac
case "$(curl -sk -c "$JAR" -b "$JAR" "$BASE/search?q=klimatyzator&category=none")" in
    *"href=\"$TXT_DOC\""*) echo "FAILED: \"without a category\" finds the TXT"; exit 1 ;;
    *) echo "    filter \"without a category\": TXT not found (correct)" ;;
esac

echo "==> Hard deletion of a version (ADR-038): 404, file gone, index consistent, no names in logs/audit"
DEL_NAME="smoke-usun-$(python3 -c 'import secrets; print(secrets.token_hex(6))').txt"
SAMPLE_V3="$(mktemp)"
printf 'Notatka do usuniecia, wersja trzecia.\n' > "$SAMPLE_V3"
expect "upload version 3" 303 "$(status -X POST "$BASE$TXT_DOC/versions" \
    -F "csrf_token=$(token "$TXT_DOC")" -F "note=smoke" -F "file=@$SAMPLE_V3;filename=$DEL_NAME;type=text/plain")"
rm -f "$SAMPLE_V3"
V3=""
for _ in $(seq 60); do
    fragment="$(curl -sk -c "$JAR" -b "$JAR" -H "HX-Request: true" "$BASE$TXT_DOC/status")"
    case "$fragment" in
        *badge-done*) V3="$(printf '%s' "$fragment" | sed -n 's|.*/ingestion/versions/\([0-9a-f-]*\)/parts.*|\1|p' | head -n 1)" ;;
        *badge-failed*) echo "FAILED: version 3 was not processed"; exit 1 ;;
    esac
    [ -n "$V3" ] && [ "$V3" != "$V2" ] && break
    V3=""
    sleep 2
done
[ -n "$V3" ] || { echo "FAILED: version 3 is not \"ready\""; exit 1; }
psql_app() { compose exec -T db psql -U postgres -d "${APP_DB_NAME:-baza_wiedzy}" -tAc "$1"; }
KEY="$(psql_app "SELECT storage_key FROM doc_versions WHERE id = '$V3'" | tr -d '[:space:]')"
FILE="/data/storage/originals/$(printf '%s' "$KEY" | cut -c1-2)/$(printf '%s' "$KEY" | cut -c3-4)/$KEY"
compose exec -T app test -f "$FILE" || { echo "FAILED: the file of version 3 is not where expected"; exit 1; }
expect "download version 3" 200 "$(status "$BASE$TXT_DOC/versions/$V3/download")"
expect "deletion page" 200 "$(status "$BASE$TXT_DOC/versions/$V3/delete")"
expect "wrong confirmation" 422 "$(status -X POST "$BASE$TXT_DOC/versions/$V3/delete" \
    --data-urlencode confirm=2 --data-urlencode reason=erasure \
    --data-urlencode "csrf_token=$(token "$TXT_DOC/versions/$V3/delete")")"
expect "delete version 3" 303 "$(status -X POST "$BASE$TXT_DOC/versions/$V3/delete" \
    --data-urlencode confirm=3 --data-urlencode reason=erasure \
    --data-urlencode "csrf_token=$(token "$TXT_DOC/versions/$V3/delete")")"
expect "delete version 3 again (double click)" 303 "$(status -X POST "$BASE$TXT_DOC/versions/$V3/delete" \
    --data-urlencode confirm=3 --data-urlencode reason=erasure \
    --data-urlencode "csrf_token=$(token "$TXT_DOC")")"
expect "download of the deleted version" 404 "$(status "$BASE$TXT_DOC/versions/$V3/download")"
if compose exec -T app test -e "$FILE"; then echo "FAILED: the file of the deleted version is still on disk"; exit 1; fi
echo "    file of version 3 removed from the disk"
[ "$(psql_app "SELECT count(*) FROM doc_file_deletions")" = "0" ] \
    || { echo "FAILED: a file deletion is still pending"; exit 1; }
[ "$(psql_app "SELECT count(*) FROM audit_log WHERE action = 'document.version_delete' AND details->>'version_id' = '$V3'")" = "1" ] \
    || { echo "FAILED: not exactly one audit entry document.version_delete"; exit 1; }
if psql_app "SELECT details::text FROM audit_log WHERE entity_id = '${TXT_DOC#/documents/}'" | grep -iF -e "smoke-usun" -e "$TITLE" -e "smoke Lodz" -e "Łódź" >/dev/null; then
    echo "FAILED: the audit log of the document contains a title or a file name"; exit 1
fi
echo "    audit: one document.version_delete, no title or file name"
if compose exec -T app baza-wiedzy search-check >/dev/null 2>&1; then
    echo "    search-check: index consistent after the deletion"
else
    echo "FAILED: search-check reports differences after the deletion:"
    compose exec -T app baza-wiedzy search-check || true
    exit 1
fi
search_has klimatyzator || { echo "FAILED: the published version 2 is no longer found"; exit 1; }
if compose logs --no-color proxy app worker ocr-worker db 2>&1 | grep "$DEL_NAME" >/dev/null; then
    echo "FAILED: the file name of the deleted version appears in a container log"; exit 1
fi
echo "    logs: no file name of the deleted version"

echo "==> Search phrases never reach a log (query string, Referer, HX-Current-URL, redirects)"
PHRASE="tajnafraza$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
status -H "Referer: $BASE/search?q=$PHRASE" -H "HX-Current-URL: $BASE/search?q=$PHRASE" \
    "$BASE/documents?q=$PHRASE&page=1" > /dev/null
expect "search with the phrase" 200 "$(status "$BASE/search?q=$PHRASE&sort=date")"
expect "search with an unbalanced quote" 200 "$(status "$BASE/search?q=%22$PHRASE")"
curl -sk -D "$HEADERS" -o /dev/null "$BASE/documents?q=$PHRASE"  # no session: login redirect
grep -qi "^location: /login?next=.*$PHRASE" "$HEADERS" \
    || { echo "FAILED: the login redirect does not carry the request (test is not meaningful)"; exit 1; }
tr -d '\r' < "$HEADERS" | grep -i "^referrer-policy: same-origin$" >/dev/null \
    || { echo "FAILED: Referrer-Policy: same-origin missing"; exit 1; }
rm -f "$HEADERS"
# Wait until the proxy has written the filtered request (its log is flushed asynchronously).
for _ in $(seq 1 15); do
    compose logs --no-color proxy 2>&1 | grep '/documents?\[removed\]' >/dev/null && break
    sleep 1
done
if compose logs --no-color proxy app worker ocr-worker db 2>&1 | grep "$PHRASE" >/dev/null; then
    echo "FAILED: the search phrase appears in a container log:"
    compose logs --no-color proxy app worker ocr-worker db 2>&1 | grep -n "$PHRASE" | cut -c1-200
    exit 1
fi
# File names and CSRF tokens stay out of the proxy log as well (Content-Disposition, X-CSRF-Token).
if compose logs --no-color proxy 2>&1 | grep -i 'smoke Lodz\|smoke%20\|Content-Disposition\|X-Csrf-Token' >/dev/null; then
    echo "FAILED: the proxy log contains a file name or a CSRF token"; exit 1
fi
compose logs --no-color proxy 2>&1 | grep '/documents?\[removed\]' >/dev/null \
    || { echo "FAILED: the proxy access log does not show the filtered request"; exit 1; }
echo "    proxy, app, worker, ocr-worker, db logs: no search phrase; proxy log: no file name, no CSRF token"

echo "==> Backup (ADR-041): encrypted dump and originals, verification, status.json, remote hook, failures"
# Synthetic keys and directories outside the repository, removed by cleanup().
BK_WORK="$(mktemp -d)"
mkdir -p "$BK_WORK/keys" "$BK_WORK/remote"
age-keygen -o "$BK_WORK/keys/admin.key" 2>/dev/null
age-keygen -o "$BK_WORK/keys/spare.key" 2>/dev/null
{ age-keygen -y "$BK_WORK/keys/admin.key"; age-keygen -y "$BK_WORK/keys/spare.key"; } > "$BK_WORK/keys/recipients.txt"
backup() { BACKUP_DIR="$BK_WORK/backups" BACKUP_AGE_RECIPIENTS="$BK_WORK/keys/recipients.txt" \
    ./scripts/backup.sh "$@" --env-file "$ENV_FILE" --project "$PROJECT"; }
bk_expect() {  # bk_expect <label> <wanted exit code> <command...>
    local label="$1" wanted="$2" got=0
    shift 2
    "$@" >> "$BK_WORK/output.log" 2>&1 || got=$?
    [ "$got" = "$wanted" ] || { echo "FAILED: $label: exit $got, expected $wanted"; tail -n 5 "$BK_WORK/output.log"; exit 1; }
    echo "    $label: exit $got"
}
bk_expect "backup --dry-run" 0 backup --dry-run
[ ! -e "$BK_WORK/backups" ] || { echo "FAILED: --dry-run wrote to BACKUP_DIR"; exit 1; }
# shellcheck disable=SC2016  # $1 is expanded by the hook's own shell
BACKUP_REMOTE_CMD='cp -R "$1" "'"$BK_WORK"'/remote/"' bk_expect "backup with a remote copy (local directory)" 0 backup
BK_DIR="$(find "$BK_WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*' | head -n 1)"
for f in db.dump.age files.tar.age manifest.json SHA256SUMS; do
    [ -f "$BK_DIR/$f" ] || { echo "FAILED: backup file $f missing"; exit 1; }
done
[ "$(stat -c %a "$BK_DIR/db.dump.age")" = 600 ] || { echo "FAILED: backup files are not 0600"; exit 1; }
cmp -s "$BK_DIR/SHA256SUMS" "$BK_WORK/remote/$(basename "$BK_DIR")/SHA256SUMS" \
    || { echo "FAILED: the remote copy differs"; exit 1; }
bk_expect "verify with the spare key (decrypt, pg_restore --list, tar -t)" 0 \
    backup verify "$BK_DIR" --identity "$BK_WORK/keys/spare.key"
WANT="$(psql_app "SELECT count(*) FROM doc_versions")"
GOT="$(sed -n 's/^  "versions": \([0-9]*\),$/\1/p' "$BK_DIR/manifest.json")"
[ "$WANT" = "$GOT" ] || { echo "FAILED: manifest has $GOT versions, database $WANT"; exit 1; }
if ! { grep '"last_exit_code": 0,' "$BK_WORK/backups/status.json" >/dev/null \
        && grep '"remote": "ok",' "$BK_WORK/backups/status.json" >/dev/null; }; then
    echo "FAILED: status.json does not show a successful run with remote ok"; exit 1
fi
AGE_S="$(backup status --age-seconds)"
[ "$AGE_S" -lt 300 ] || { echo "FAILED: status --age-seconds = $AGE_S"; exit 1; }
cp -R "$BK_DIR" "$BK_WORK/tampered"
printf 'x' >> "$BK_WORK/tampered/files.tar.age"
bk_expect "verify of a changed backup" 4 backup verify "$BK_WORK/tampered"
bk_expect "invalid input: unknown option" 2 backup --no-such-option
printf '%s\n' "$(head -n 1 "$BK_WORK/keys/recipients.txt")" > "$BK_WORK/keys/one.txt"
bk_expect "invalid input: only one recipient" 2 env BACKUP_AGE_RECIPIENTS="$BK_WORK/keys/one.txt" \
    ./scripts/backup.sh --env-file "$ENV_FILE" --project "$PROJECT"
bk_expect "invalid input: BACKUP_DIR inside the project" 2 env BACKUP_DIR="$PWD/backups" \
    ./scripts/backup.sh --env-file "$ENV_FILE" --project "$PROJECT"
( exec 8>"$BK_WORK/backups/.lock"; flock 8; sleep 15 ) &
LOCK_PID=$!
sleep 1
bk_expect "a second backup while one runs" 5 backup
kill "$LOCK_PID" 2>/dev/null || true; wait "$LOCK_PID" 2>/dev/null || true
sleep 1  # a new backup directory needs a new second
BACKUP_REMOTE_CMD=false bk_expect "remote copy fails (backup kept, exit 3)" 3 backup
grep '"remote": "failed",' "$BK_WORK/backups/status.json" >/dev/null \
    || { echo "FAILED: status.json does not show the failed remote copy"; exit 1; }
# Existing backups (name and checksums): no failed or interrupted run may change them.
bk_snapshot() { find "$BK_WORK/backups" -mindepth 2 -maxdepth 2 -path '*/2*/SHA256SUMS' -printf '%h\n' \
    | sort | while IFS= read -r d; do printf '%s %s\n' "$(basename "$d")" "$(sha256sum < "$d/SHA256SUMS")"; done; }
# A version deleted while a backup runs (after the dump, before the archive): a test double of
# tar in the app container deletes one with the deletion service right before the real tar.
# The first attempt is inconsistent and discarded, the automatic second one succeeds.
compose exec -T -u root app sh -c 'cat > /usr/local/bin/tar && chmod 755 /usr/local/bin/tar' < tests/ops/fake_tar/tar
compose exec -T -u root app sh -c 'cat > /tmp/delete_one_version.py && chmod 644 /tmp/delete_one_version.py' \
    < tests/ops/fake_tar/delete_one_version.py
fake_deletes() { compose exec -T app sh -c "echo $1 > /tmp/fake-tar-deletes"; }
SAMPLE_V4="$(mktemp)"
for n in 4 5; do  # with version 1: three versions to delete during backups
    printf 'Notatka testowa, wersja %s.\n' "$n" > "$SAMPLE_V4"
    expect "upload version $n (to be deleted during a backup)" 303 "$(status -X POST "$BASE$TXT_DOC/versions" \
        -F "csrf_token=$(token "$TXT_DOC")" -F "note=smoke" -F "file=@$SAMPLE_V4;filename=v$n.txt;type=text/plain")"
done
rm -f "$SAMPLE_V4"
VERSIONS_BEFORE="$(psql_app "SELECT count(*) FROM doc_versions")"
sleep 1
fake_deletes 1
bk_expect "a version deleted during the backup: discarded, retried once" 0 backup
grep "retrying once" "$BK_WORK/output.log" >/dev/null \
    || { echo "FAILED: no automatic second attempt after an inconsistent backup"; exit 1; }
NEWEST="$(find "$BK_WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*' -printf '%f\n' | sort | tail -n 1)"
GOT="$(sed -n 's/^  "versions": \([0-9]*\),$/\1/p' "$BK_WORK/backups/$NEWEST/manifest.json")"
[ "$GOT" = $((VERSIONS_BEFORE - 1)) ] \
    || { echo "FAILED: the retried backup has $GOT versions, expected $((VERSIONS_BEFORE - 1))"; exit 1; }
bk_expect "verify of the retried backup" 0 backup verify "$BK_WORK/backups/$NEWEST" --identity "$BK_WORK/keys/admin.key"
# Deleted during both attempts: exit 7, its own status message, nothing else touched.
BEFORE="$(bk_snapshot)"
sleep 1
fake_deletes 2
bk_expect "versions deleted during both attempts" 7 backup
if ! { grep '"last_exit_code": 7,' "$BK_WORK/backups/status.json" >/dev/null \
        && grep '"last_message": "inconsistent: ' "$BK_WORK/backups/status.json" >/dev/null \
        && grep "\"last_success_dir\": \"$NEWEST\"" "$BK_WORK/backups/status.json" >/dev/null; }; then
    echo "FAILED: status.json does not show exit 7 (inconsistent) with the last success kept"; exit 1
fi
[ "$(bk_snapshot)" = "$BEFORE" ] || { echo "FAILED: an inconsistent run changed the existing backups"; exit 1; }
# Interrupted (kill -9 of the whole run during the archive): existing backups untouched, the
# .partial directory is no backup, and the next run of the day replaces the earlier one only
# after it is complete and verified.
BEFORE="$(bk_snapshot)"
compose exec -T app sh -c 'echo 15 > /tmp/fake-tar-sleep'
sleep 1
setsid env BACKUP_DIR="$BK_WORK/backups" BACKUP_AGE_RECIPIENTS="$BK_WORK/keys/recipients.txt" \
    ./scripts/backup.sh --env-file "$ENV_FILE" --project "$PROJECT" >> "$BK_WORK/output.log" 2>&1 &
RUN_PID=$!
for _ in $(seq 300); do  # the dump is done once the file list for tar is written
    [ -z "$(find "$BK_WORK/backups" -maxdepth 2 -path '*/.partial-*/.wanted')" ] || break
    sleep 0.1
done
sleep 1
kill -KILL -- "-$RUN_PID" 2>/dev/null || true
wait "$RUN_PID" 2>/dev/null || true
sleep 2  # the docker exec children end with their pipes
[ -n "$(find "$BK_WORK/backups" -mindepth 1 -maxdepth 1 -name '.partial-*')" ] \
    || { echo "FAILED: the interrupted run was not interrupted (no .partial left)"; exit 1; }
[ "$(bk_snapshot)" = "$BEFORE" ] || { echo "FAILED: an interrupted run changed the existing backups"; exit 1; }
echo "    interrupted run (kill -9): existing backups unchanged"
compose exec -T -u root app rm -f /usr/local/bin/tar /tmp/delete_one_version.py /tmp/fake-tar-deletes /tmp/fake-tar-sleep
sleep 1
bk_expect "the next run after an interrupted one" 0 backup
TODAY="$(date -u +%Y-%m-%d)"
NEWEST="$(find "$BK_WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*' -printf '%f\n' | sort | tail -n 1)"
[ "$(find "$BK_WORK/backups" -mindepth 1 -maxdepth 1 -type d -name "${TODAY}_*" | wc -l)" = 1 ] \
    || { echo "FAILED: the retention kept more than the newest backup of the day"; exit 1; }
bk_expect "the backup that replaced the earlier ones of the day" 0 backup verify "$BK_WORK/backups/$NEWEST"
# Damaged storage: an original of an existing version is gone -> the backup fails.
GONE="$(psql_app "SELECT storage_key FROM doc_versions ORDER BY id LIMIT 1")"
compose exec -T app sh -c "rm -f /data/storage/originals/${GONE:0:2}/${GONE:2:2}/$GONE"
BEFORE="$(bk_snapshot)"
sleep 1
bk_expect "an original missing for an existing version" 1 backup
[ "$(bk_snapshot)" = "$BEFORE" ] || { echo "FAILED: a failed run changed the existing backups"; exit 1; }
GONE_ID="$(psql_app "SELECT id FROM doc_versions WHERE storage_key = '$GONE'")"
grep -F "$GONE_ID" "$BK_WORK/output.log" >/dev/null \
    || { echo "FAILED: the ID of the version without its file is not reported"; exit 1; }
if ! { grep '"last_exit_code": 1,' "$BK_WORK/backups/status.json" >/dev/null \
        && grep '"last_success_dir": "2' "$BK_WORK/backups/status.json" >/dev/null; }; then
    echo "FAILED: status.json lost the last success after a failed run"; exit 1
fi
[ "$(find "$BK_WORK/backups" -maxdepth 1 -name '.partial-*' | wc -l)" = 1 ] \
    || { echo "FAILED: a failed run left a .partial directory (only the killed run's may stay)"; exit 1; }
# No file name, title or e-mail subject in the output, the manifest or the status file.
psql_app "SELECT original_filename FROM doc_versions UNION SELECT title FROM doc_documents" > "$BK_WORK/names"
find "$BK_WORK/backups" "$BK_WORK/remote" -name manifest.json > "$BK_WORK/manifests"
[ -s "$BK_WORK/manifests" ] || { echo "FAILED: no manifest left to check"; exit 1; }
while IFS= read -r name; do
    [ -n "$name" ] || continue
    case "$PROJECT $PREFIX $VERSION" in
        *"$name"*) continue ;;  # a synthetic title like "smoke" is part of the project name
    esac
    rc=0
    # shellcheck disable=SC2046  # one path per line, no spaces (mktemp)
    grep -F -- "$name" "$BK_WORK/output.log" "$BK_WORK/backups/status.json" $(cat "$BK_WORK/manifests") >/dev/null || rc=$?
    case "$rc" in
        0) echo "FAILED: a file name or title (synthetic: \"$name\") appears in the backup output, manifest or status"; exit 1 ;;
        1) ;;
        *) echo "FAILED: the file name check could not read its files"; exit 1 ;;
    esac
done < "$BK_WORK/names"
echo "    output, manifest and status.json: no file names or titles"
# A large store without gigabytes (regression, Phase 6 stage B): 30,000 versions with one-byte
# files and text parts behind them in the dump. pg_restore, which reads the storage keys from
# the dump stream, stops reading after doc_versions; the data after it (ing_parts, srch_*) used
# to break tee with SIGPIPE ("database dump failed"), which the small corpus above never shows.
compose exec -T app sh -c "mkdir -p /data/storage/originals/${GONE:0:2}/${GONE:2:2} && printf x > /data/storage/originals/${GONE:0:2}/${GONE:2:2}/$GONE"
LARGE=30000
psql_app "
WITH d AS (SELECT id, owner_id FROM doc_documents ORDER BY created_at LIMIT 1),
     v AS (
        INSERT INTO doc_versions (id, document_id, version_no, kind, original_filename, size_bytes,
                                  sha256, storage_key, uploaded_by, processing_status)
        SELECT gen_random_uuid(), d.id, 100000 + g, 'txt', 'syn-' || g || '.txt', 1,
               md5(g::text) || md5(g::text), replace(gen_random_uuid()::text, '-', ''), d.owner_id, 'done'
        FROM d, generate_series(1, $LARGE) AS g
        RETURNING id)
INSERT INTO ing_parts (version_id, seq, part_type, origin, chunk_no, language, text, char_count)
SELECT v.id, 1, 'body', '[]'::jsonb, 1, 'pl', t.s, length(t.s)
FROM v, LATERAL (SELECT string_agg(md5(random()::text), ' ') AS s FROM generate_series(1, 12)) AS t;
" >/dev/null
psql_app "SELECT storage_key FROM doc_versions WHERE version_no > 100000" \
    | compose exec -T app python -c '
import os, sys
for key in sys.stdin.read().split():
    d = f"/data/storage/originals/{key[:2]}/{key[2:4]}"
    os.makedirs(d, exist_ok=True)
    with open(f"{d}/{key}", "wb") as f:
        f.write(b"x")
'
TOTAL="$(psql_app "SELECT count(*) FROM doc_versions")"
sleep 1
bk_expect "a backup of $LARGE more versions with tiny files and text behind them in the dump" 0 backup
NEWEST="$(find "$BK_WORK/backups" -mindepth 1 -maxdepth 1 -type d -name '2*' -printf '%f\n' | sort | tail -n 1)"
GOT="$(sed -n 's/^  "versions": \([0-9]*\),$/\1/p' "$BK_WORK/backups/$NEWEST/manifest.json")"
GOT_FILES="$(sed -n 's/^  "files": \([0-9]*\),$/\1/p' "$BK_WORK/backups/$NEWEST/manifest.json")"
[ "$GOT" = "$TOTAL" ] && [ "$GOT_FILES" = "$TOTAL" ] \
    || { echo "FAILED: large store: manifest has $GOT versions and $GOT_FILES files, the database $TOTAL"; exit 1; }
bk_expect "verify of the large backup" 0 backup verify "$BK_WORK/backups/$NEWEST" --identity "$BK_WORK/keys/admin.key"
echo "    large store: $TOTAL versions and files in the backup"

echo "==> Operations (stage E): monitor.sh collect/get, storage_cleanup.sh, restore_drill.sh guard"
ops() { BACKUP_DIR="$BK_WORK/backups" MONITOR_FILE="$BK_WORK/metrics.json" RESTORE_DRILL_STATUS="$BK_WORK/drill.json" \
    BW_LOCK_DIR="$BK_WORK" "$@"; }
bk_expect "monitor.sh collect (every value readable)" 0 ops ./scripts/monitor.sh collect --env-file "$ENV_FILE" --project "$PROJECT"
metric() { ops ./scripts/monitor.sh get "$1"; }
[ "$(metric ready_http)" = 200 ] && [ "$(metric ready_ok_checks)" = 5 ] \
    || { echo "FAILED: monitor.sh: ready_http $(metric ready_http), ready_ok_checks $(metric ready_ok_checks)"; exit 1; }
[ "$(metric backup_age_seconds)" -lt 900 ] && [ "$(metric backup_last_exit_code)" = 0 ] \
    || { echo "FAILED: monitor.sh backup values"; exit 1; }
[ "$(metric size_originals_bytes)" -gt 0 ] && [ "$(metric queue_ocr_dead)" -ge 0 ] && [ "$(metric restore_drill_age_seconds)" = -1 ] \
    || { echo "FAILED: monitor.sh sizes, queues or drill"; exit 1; }
[ "$(stat -c %a "$BK_WORK/metrics.json")" = 644 ] || { echo "FAILED: metrics.json is not 0644"; exit 1; }
if awk 'NR > 1 && $0 != "}" && $0 !~ /^  "[a-z0-9_]+": -?[0-9]+,?$/ { bad = 1 } END { exit !bad }' "$BK_WORK/metrics.json"; then
    echo "FAILED: metrics.json holds something else than numbers"; exit 1
fi
bk_expect "monitor.sh get of an unknown key" 1 ops ./scripts/monitor.sh get no_such_key
echo "    metrics: $(ops ./scripts/monitor.sh keys | awk 'END { print NR }') values, /ready $(metric ready_ok_checks)/5, queue ocr waiting $(metric queue_ocr_waiting)"
bk_expect "storage_cleanup.sh --dry-run" 0 ops ./scripts/storage_cleanup.sh --dry-run --env-file "$ENV_FILE" --project "$PROJECT"
bk_expect "storage_cleanup.sh" 0 ops ./scripts/storage_cleanup.sh --env-file "$ENV_FILE" --project "$PROJECT"
( exec 8>>"$BK_WORK/baza-wiedzy-ops-$PROJECT.lock"; flock 8; sleep 15 ) &
LOCK_PID=$!
sleep 1
bk_expect "storage_cleanup.sh during a backup, restore, update or rollback" 5 \
    ops ./scripts/storage_cleanup.sh --env-file "$ENV_FILE" --project "$PROJECT"
kill "$LOCK_PID" 2>/dev/null || true; wait "$LOCK_PID" 2>/dev/null || true
bk_expect "restore_drill.sh named like the installation" 2 \
    ops env RESTORE_DRILL_PROJECT="$PROJECT" RESTORE_DRILL_IDENTITY="$BK_WORK/keys/admin.key" \
    ./scripts/restore_drill.sh --env-file "$ENV_FILE" --project "$PROJECT"
bk_expect "restore_drill.sh --dry-run" 0 ops env RESTORE_DRILL_IDENTITY="$BK_WORK/keys/admin.key" \
    ./scripts/restore_drill.sh --dry-run --env-file "$ENV_FILE" --project "$PROJECT"
[ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT-drill")" ] \
    || { echo "FAILED: the drill dry run started containers"; exit 1; }

expect "logout" 303 "$(status -X POST "$BASE/logout" --data-urlencode "csrf_token=$(token /)")"
expect "admin panel after logout" 303 "$(status "$BASE/admin/users")"
rm -f "$JAR"
echo "==> Smoke test passed: /ready 5 x ok, worker healthchecks, network isolation, login, admin panel, TXT, PDF and scan (OCR in ocr-worker; on hold + \"Uruchom OCR\") processed to \"ready\", multi-file form without JavaScript and upload limits, publish, search and download, new version and its publication, category filter and facet, hard deletion of a version, PDF preview, no search phrase in logs, encrypted backup with verification (also of 30,000 versions), metrics, storage cleanup and drill guard, logout"
exit 0
