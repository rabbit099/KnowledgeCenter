# Deployment and operations

> Applies to: v0.7.0 · Last reviewed: 2026-12-18

Everything an operator needs: installing, configuring, updating, rolling back, backing up, restoring, monitoring.

## Requirements

- Linux server (Ubuntu 24.04 LTS tested in CI) with Docker Engine 29+ (containerd image store) and the Docker Compose plugin; on the host `git`, `age`, `flock` (util-linux), `curl`, `logrotate` and systemd for the timers. Step by step: [installation.md](installation.md).
- Access to `ghcr.io` (or the offline procedure below).
- A DNS name for the application and a TLS certificate (internal CA or Let's Encrypt — to be decided).
- Reachability of the domain controller over LDAPS (port 636) and a service account for LDAP reads.
- Recommended size: 4 vCPU and 8 GB of memory; the defaults are sized for it ([Memory and CPU budget](#memory-and-cpu-budget-8-gb--4-vcpu)). OCR is the largest consumer: on fewer cores lower `OCR_CPUS` and `OCR_JOBS`.
- Disk space: for documents (originals + derived copies + database). Plan 3× the size of the uploaded files as a starting point; backups need their own space (`BACKUP_DIR`, Backup), the optional restore drill twice the size of a backup in Docker's directory while it runs. Page previews of PDF files (ADR-039) add about 110 KB per text page and 200 KB per scanned page (at most 30 pages per version), about 0.6 MB per PDF version on average: plan 0.6 GB per 1,000 PDF versions (`make perf-preview`; ADR-039).

## Layout on the server

```
/srv/baza-wiedzy/       # git checkout of tag vX.Y.Z (offline server: the release files of the bundle)
├── docker-compose.yml
├── .env                 # configuration and secrets (chmod 600)
├── scripts/             # update.sh, rollback.sh, backup.sh, restore.sh (lib/ops.sh: shared lock)
├── secrets/tls/         # cert.pem and key.pem, only with TLS_MODE=files
├── secrets/ldap/        # ca.pem and bind_password for Active Directory (owner 10001, mode 400)
└── logs/                # update.log, backup.log; update.previous and releases/<version>/ for rollback.sh
```

Data lives in Docker named volumes of the Compose project `baza-wiedzy`: `pgdata` (database), `storage` (uploaded and derived files, mounted at `/data/storage` in `app`, `worker` and `ocr-worker`), `redis-data` (queue), `caddy-data` and `caddy-config` (certificates, including Caddy's internal CA), `clamav-db` (only with the `antivirus` profile). List them with `docker volume ls --filter name=baza-wiedzy`. `docker compose down` keeps them; `docker compose down -v` **deletes all data**.

## Configuration

All settings are environment variables in `.env`; `.env.example` in the repository documents every variable and is the source of truth. Key variables:

| Variable | Meaning |
|---|---|
| `APP_NAME` | Display name (default "Baza Wiedzy") |
| `APP_VERSION` | Tag of the project images to run, for example `0.1.0` (required by `docker-compose.yml`). It only selects images: the application reports its own version from the installed package (`version` in `pyproject.toml`), shown on `/health`, `/ready` and in the page footer |
| `LOG_LEVEL` | `DEBUG`, `INFO` (default), `WARNING`, `ERROR`; logs are JSON lines (see Monitoring) |
| `ENABLED_MODULES` | Optional modules to run, comma-separated (default `documents,ingestion,search`); the core is always on |
| `PUBLIC_HOSTNAME` | DNS name used by Caddy |
| `TLS_MODE` | `internal`, `files` or `acme` |
| `SECRET_KEY` | Signs CSRF tokens; at least 32 characters, the application refuses to start otherwise. Generate: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `SESSION_IDLE_MINUTES`, `SESSION_ABSOLUTE_HOURS` | Session idle limit (120) and absolute lifetime (12) |
| `LOGIN_WINDOW_MINUTES`, `LOGIN_LOCKOUT_MINUTES`, `LOGIN_MAX_FAILURES_ACCOUNT`, `LOGIN_MAX_FAILURES_ACCOUNT_IP`, `LOGIN_MAX_FAILURES_IP` | Failed-login limits ([auth-and-permissions.md](auth-and-permissions.md)) |
| `DOCKER_SUBNET`, `PROXY_IP` | Fixed Docker network of the stack (default `172.30.70.0/24`) and the proxy's address inside it (`172.30.70.10`); the app trusts `X-Forwarded-For` only from `PROXY_IP` |
| `HTTP_PORT`, `HTTPS_PORT` | Host ports of the proxy (default 80, 443) |
| `IMAGE_PREFIX` | Registry and name prefix of the images, for example `ghcr.io/rabbit099/baza-wiedzy` |
| `BACKEND_SUBNET` | Internal network of `app`, `worker`, `ocr-worker`, `db`, `redis` without internet access (default `172.30.72.0/24`; change it if it collides with a company network, ADR-024) |
| `ACME_EMAIL`, `MAX_REQUEST_MB` | Let's Encrypt contact (`TLS_MODE=acme`); largest request body accepted by the proxy in MiB, like the application's limits (default 501, keep it `UPLOAD_MAX_TOTAL_MB` + 1; a request announcing more in `Content-Length` gets the proxy's page "Za duże żądanie" (413) at once, before the application, a body without `Content-Length` when it passes the limit; a smaller value lowers the total the application accepts to `MAX_REQUEST_MB` − 1, a value not above `MAX_UPLOAD_MB` stops the application at start) |
| `MAX_UPLOAD_MB`, `STORAGE_DIR` | Largest uploaded file (default 50 MB); storage volume path in the containers (default `/data/storage`) |
| `UPLOAD_MAX_FILES`, `UPLOAD_MAX_TOTAL_MB`, `UPLOAD_BATCH_HOURS` | Files per upload form (50), their total size (500 MB; the app container needs that much free temporary disk), hours a possible duplicate waits for a decision (24) |
| `INGEST_MAX_ATTEMPTS`, `INGEST_RETRY_MIN_SECONDS`, `INGEST_RETRY_MAX_SECONDS`, `INGEST_TIME_LIMIT_SECONDS`, `INGEST_STALE_MINUTES` | Processing in the worker: attempts for transient errors (3), delay between them (30 s doubling up to 600 s), time limit of one attempt (900 s), age after which a version still "processing" counts as interrupted (30 min, keep it above the time limit) |
| `INGEST_MAX_DEPTH`, `INGEST_MAX_PARTS`, `INGEST_MAX_TEXT_MB`, `LANGUAGE_MIN_LETTERS` | Extraction limits per file: e-mail attachment depth (3), parts (2000), text (50 MB); letters needed before a language is detected (40) |
| `OUTBOX_RETENTION_DAYS`, `SCAN_HOOK` | Days a delivered event stays in `ing_outbox` (7); virus scan step before extraction (`none`, the only value for now) |
| `POSTGRES_PASSWORD` | Password of the PostgreSQL superuser; used only inside the `db` container |
| `APP_DB_USER` / `APP_DB_PASSWORD` / `APP_DB_NAME` | Non-superuser that owns the application database; the application and migrations use it. `DATABASE_URL` is built from these in `docker-compose.yml` |
| `POSTGRES_MAX_CONNECTIONS`, `POSTGRES_SHARED_BUFFERS` | Explicit connection limit and shared buffers (see below) |
| `DB_MEMORY_LIMIT`, `APP_MEMORY_LIMIT`, `WORKER_MEMORY_LIMIT`, `REDIS_MEMORY_LIMIT`, `CLAMAV_MEMORY_LIMIT` | Container memory limits |
| `WORKER_PROCESSES` | Worker processes (default 2; one thread and one database connection each; not more than CPU cores). Memory measured with 2 processes: 173 MiB idle, below 0.5 GB under load; keep `WORKER_MEMORY_LIMIT` (default 2g) at least 1.4 GB + 0.6 GB per process ([ingestion-and-ocr.md](ingestion-and-ocr.md#native-code-in-child-processes)) |
| `OCR_MEMORY_LIMIT`, `OCR_CPUS` | Memory (default 2g) and CPU (default 2) limits of the service `ocr-worker` (one OCR document at a time, `OCR_JOBS` Tesseract processes inside). Cores of the server ≈ `WORKER_PROCESSES` + `OCR_CPUS` is a good start |
| `INGEST_MAX_PAGES`, `OCR_MIN_CHARS`, `INGEST_CHILD_MEMORY_MB`, `INGEST_CHILD_TIMEOUT_SECONDS`, `LIBREOFFICE_MEMORY_MB`, `LIBREOFFICE_TIMEOUT_SECONDS` | PDF page limit (2000) and the threshold for "needs OCR" pages (25 characters); memory and time limits of the PDF child process (1024 MB, 300 s) and of LibreOffice (1024 MB, 120 s) |
| `OCR_ENABLED`, `OCR_LANGUAGES`, `OCR_AUTO_MAX_PAGES`, `OCR_MAX_PAGES`, `OCR_TIMEOUT_SECONDS`, `OCR_PAGE_TIMEOUT_SECONDS`, `OCR_JOBS`, `OCR_MEMORY_MB`, `OCR_MAX_IMAGE_MPIXELS`, `OCR_ROTATE_THRESHOLD` | OCR of scanned pages (true, `pol+eng`, automatic up to 30 scanned pages, at most 200, 1800 s per document, 120 s per page, 2 Tesseract processes, 2048 MB each, 200 megapixels, rotation confidence 5); see ingestion-and-ocr.md |
| `PREVIEW_AUTO`, `PREVIEW_MAX_PAGES`, `PREVIEW_TIMEOUT_SECONDS`, `PREVIEW_MEMORY_MB` | Page previews of PDF files (ADR-039): render every uploaded PDF version automatically (true), pages per version (30), time for the whole file (120 s) and memory of the rendering child (1024 MB); see ingestion-and-ocr.md. Switching `PREVIEW_AUTO` on later: run `baza-wiedzy previews --missing` |
| `REDIS_PASSWORD` | Password required by Redis (`requirepass`); URL-safe characters only. `REDIS_URL` is built from it in `docker-compose.yml` |
| `MAX_UPLOAD_MB` and other limits | See [ingestion-and-ocr.md](ingestion-and-ocr.md) |
| `LDAP_*` | Active Directory login, off by default (`LDAP_ENABLED=false`). `./secrets/ldap/` is mounted read-only at `/run/secrets/ldap/` in `app` for the CA certificate and the service-account password file. Details, normalization of names and the test procedure for a real AD: [auth-and-permissions.md](auth-and-permissions.md#active-directory-ldap-over-tls) |

`ENABLED_MODULES` must have the same value for `app`, `worker` and `ocr-worker` (all read the same `.env`). At startup the application checks module dependencies and refuses to start with a message such as `module 'search' requires 'documents', which is not enabled`. `baza-wiedzy migrate` applies the migrations of the core and of **every** module, independent of `ENABLED_MODULES`: the schema is always complete, so enabling a module later needs no migration step and `/ready` compares the database with all migration heads. Disabling a module does not delete its tables or data.

Database user and privileges: the application and `baza-wiedzy migrate` connect as one database user that is **not** a superuser but **owns the application database**. That is enough for everything the migrations do: `CREATE EXTENSION pg_trgm` and `CREATE EXTENSION unaccent` (both are "trusted" extensions in PostgreSQL 13+, so the database owner may create them; the extension files are already in the `db` image), and `CREATE TEXT SEARCH DICTIONARY` / `CREATE TEXT SEARCH CONFIGURATION` (need `CREATE` on schema `public`, which the database owner has in PostgreSQL 15+). If the database is created by someone else, grant: `GRANT CREATE ON DATABASE <db> TO <user>; GRANT CREATE ON SCHEMA public TO <user>;`. `make test-db` runs the search objects as such a non-superuser, so a regression shows up in tests. On the first start of an empty `pgdata` volume, the `db` image creates this user and database from `APP_DB_USER`, `APP_DB_PASSWORD` and `APP_DB_NAME` (`docker/db/initdb/10-app-role.sh`). Changing these variables later does **not** change an existing database; change the password with `ALTER ROLE` as `postgres` and update `.env` at the same time.

**Network collisions:** the stack uses the fixed subnet `DOCKER_SUBNET` (default `172.30.70.0/24`). If the company network or a VPN route uses the same range, hosts in it become unreachable from the server (traffic goes to the Docker bridge instead), and `docker compose up` may fail with `Pool overlaps with other one on this address space`. Before the first installation check with the network administrator, and compare with `ip route` on the server. To change it, set both `DOCKER_SUBNET` and `PROXY_IP` (inside the new subnet) in `.env`, then `docker compose down && docker compose up -d` (the network is recreated; volumes are kept).

### Database connections and memory

Every PostgreSQL connection loads the Polish dictionary on first use and keeps it: about 27–30 MB per connection (measured in the spike, see [search.md](search.md)). The connection limit is therefore set explicitly and the `db` memory limit is derived from it:

- Connection budget: app 5 + 5 overflow per app process, worker 2 per worker process (the job, and the search indexing that runs while the outbox delivery holds its row; with 1 the indexing would wait for a connection that never frees), `ocr-worker` 2 (one process), plus a few for migrations, backups and manual `psql`. With 2 app processes and 2 worker processes: 2 × 10 + 2 × 2 + 2 + 6 = 32, so the default `POSTGRES_MAX_CONNECTIONS=40` leaves room.
- Memory: `DB_MEMORY_LIMIT` ≥ `POSTGRES_SHARED_BUFFERS` + `POSTGRES_MAX_CONNECTIONS` × 35 MB + 300 MB. Defaults: 256 MB + 40 × 35 MB + 300 MB ≈ 1.95 GB → `DB_MEMORY_LIMIT=2g`.
- If you raise `POSTGRES_MAX_CONNECTIONS`, raise `DB_MEMORY_LIMIT` by 35 MB per extra connection. Otherwise the kernel may kill PostgreSQL (`docker compose ps` shows `db` restarting; `docker inspect baza-wiedzy-db-1 --format '{{.State.OOMKilled}}'` prints `true`).
- Check the current values: `docker compose exec db psql -U postgres -c 'SHOW max_connections' -c 'SELECT count(*) FROM pg_stat_activity'`.

### Memory and CPU budget (8 GB / 4 vCPU)

Defaults sized for a server with 8 GB of memory and 4 vCPU. The memory column is the Docker limit of each container (`*_MEMORY_LIMIT`), the most it may use; typical use is far lower, and not every service peaks at the same time. `OCR_CPUS` is the only CPU limit: OCR can never take more than 2 cores, so the web application, the database and ordinary processing keep at least 2.

| Service | Memory limit | Typical use | CPU | What decides it |
|---|---|---|---|---|
| `db` | 2 GB (`DB_MEMORY_LIMIT`) | 0.5–1.2 GB | shared | `POSTGRES_SHARED_BUFFERS` 256 MB + `POSTGRES_MAX_CONNECTIONS` 40 × 35 MB (Polish dictionary per connection) + 300 MB |
| `app` | 1 GB (`APP_MEMORY_LIMIT`) | 0.2–0.4 GB | shared | 2 Uvicorn processes; uploads are spooled to disk, not memory: one form needs up to `UPLOAD_MAX_TOTAL_MB` (500 MB) of free temporary disk in the container |
| `worker` | 2 GB (`WORKER_MEMORY_LIMIT`) | < 0.5 GB | shared, 2 processes | `WORKER_PROCESSES` 2; LibreOffice (one DOC at a time, `LIBREOFFICE_MEMORY_MB` 1 GB address space) and the PDF child process (`INGEST_CHILD_MEMORY_MB` 1 GB) run inside it |
| `ocr-worker` | 2 GB (`OCR_MEMORY_LIMIT`) | up to about 0.5 GB while OCR runs (measured: 468 MB for 2 Tesseract processes, [ingestion-and-ocr.md](ingestion-and-ocr.md#ocr)) | at most 2 (`OCR_CPUS`) | one document at a time, `OCR_JOBS` 2 Tesseract processes (`OCR_MEMORY_MB` 2 GB address space each: a ceiling on virtual memory, not real use) |
| `redis` | 256 MB (`REDIS_MEMORY_LIMIT`) | < 50 MB | shared | job queue and heartbeats only |
| `proxy` | no limit | < 50 MB | shared | Caddy |
| **Sum of the limits** | **7.25 GB** | about 2–3 GB | 4 vCPU | leaves about 0.75 GB for the system and the proxy |

On a server with more memory, raise `OCR_MEMORY_LIMIT` first (large scans), then `DB_MEMORY_LIMIT` together with `POSTGRES_MAX_CONNECTIONS`. On more cores, raise `OCR_CPUS` and `OCR_JOBS` together (one Tesseract process per core).

## First installation

The complete runbook, from an empty VM to a monitored installation with backups and a tested restore, is [installation.md](installation.md) (each step marked human or script). In short:

1. Ubuntu 24.04, Docker Engine 29+ (containerd image store), `git`, `age`, `logrotate`.
2. `git clone --branch vX.Y.Z` of the repository into `/srv/baza-wiedzy` (offline: the release files of the bundle).
3. `docker login ghcr.io` with a token that has only `read:packages` (GHCR packages are private by default; without it `docker compose pull` fails with `denied` or `unauthorized`), or `docker load` of the offline bundle.
4. `.env` from `.env.example` (`chmod 600`), new secrets; TLS files; `docker compose pull && docker compose up -d`; `docker compose run --rm app baza-wiedzy migrate` (the worker waits for it and logs `worker startup: waiting for database migrations (schema: not migrated); run baza-wiedzy migrate` once a minute until then; the same applies in development to `make up` followed by `make migrate`); `/ready` 5 × `ok`.
5. `docker compose exec app baza-wiedzy create-admin bw-admin` (break-glass account), AD (auth-and-permissions.md), first backup and restore test, `sudo scripts/install_schedule.sh`, Zabbix.

## Releases

- Versioning: SemVer. A Git tag `vX.Y.Z` on `main` triggers `.github/workflows/release.yml`. First release: `v0.1.0` (2026-11-12).
- Before tagging: set `version = "X.Y.Z"` in `pyproject.toml` (the application reads its version from there), move `[Unreleased]` in both changelogs under `## [X.Y.Z] - YYYY-MM-DD`, add a new empty `[Unreleased]`, commit, then `git tag vX.Y.Z && git push origin vX.Y.Z`. Check locally first: `uv run python scripts/check_release.py vX.Y.Z` must print `Release vX.Y.Z matches pyproject.toml and both changelogs.`
- The workflow (1) refuses the release if the tagged commit is not on `main` (`git merge-base --is-ancestor`; tag the commit of `main` after the release PR is merged, not a commit of a feature branch), if the tag differs from `pyproject.toml` or if a changelog has no `## [X.Y.Z]` section, (2) runs the complete CI (including the smoke test) and the restore and update tests (`make restore-test`, ADR-042; `make update-test`, ADR-043), (3) builds and pushes four images for `linux/amd64`: `ghcr.io/rabbit099/baza-wiedzy-app`, `-worker`, `-db`, `-proxy`, all tagged `X.Y.Z` (no `latest`). Each image carries the labels `org.opencontainers.image.version`, `.revision` (the commit SHA), `.source` and `.created`. The run summary lists every image with its digest; record them in the release notes.
- Check what a server runs: `docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' <image>`.
- Workflow security: actions are pinned to commit SHAs; the default token is read-only (`contents: read`), only the publish job of `release.yml` gets `packages: write`; CI uses no secrets, so pull requests from forks have nothing to leak.

CI (`.github/workflows/ci.yml`, on pushes to `main` and on pull requests) runs three jobs: `quality` (`make lint`: ruff, mypy, import-linter; `make test`; `make docs-check`), `integration` (`make test-db`: PostgreSQL from the project image and Redis) and `images` (`make smoke`: builds the four images for `linux/amd64`, starts `docker-compose.yml`, migrates, requires `/ready` to report 5 × `ok`, then creates a break-glass admin and checks through the proxy: wrong password 401, login, admin panel and audit log 200, logout; and makes, verifies and breaks on purpose a backup of its synthetic data, ADR-041). `quality` and `images` install `age` from the Ubuntu package first; `make test` runs the backup script tests in `tests/ops` (skipped without `age`). The restore test and, in parallel, the update test (`.github/workflows/restore-test.yml`; also on changes to `.env.example` and migrations) run on pushes to `main` and pull requests that change `scripts/`, `docker/`, `docker-compose*.yml` or `tests/ops/`, and on every tag (Restore test). Run the same locally before pushing.

## Updating

`scripts/update.sh` (Phase 6 stage C, ADR-043) updates the running installation to another release. The installation directory is a **git checkout at the tag of the release** (decided 2026-12-17); `update.sh` runs from the files of the **target** release (its `docker-compose.yml`, `.env.example` and `scripts/`) and refuses (exit 18) when the checkout is not at tag `vX.Y.Z` or has local changes other than `.env` and `logs/` (both ignored by git, like `secrets/`). An offline server uses the release files of the offline bundle instead, with the same rule (Offline server).

```
cd /srv/baza-wiedzy
git fetch --tags && git checkout v1.2.0         # offline server: unpack the release files (Offline server)
./scripts/update.sh 1.2.0 --dry-run              # every check and the plan; nothing is changed
./scripts/update.sh 1.2.0 --backup               # --backup: make a backup first unless one is fresh
```

What `update.sh` does, in this order (it stops at the first problem and says what to do):
1. **Checks that change nothing**: no backup, restore, update or rollback of the project runs (one lock for all four); the files are release `X.Y.Z` (above); Docker answers; `.env` has every variable that `.env.example` of the release sets (compared by **name** only, values are never read or printed; variables only commented out in `.env.example` are optional); `docker compose config` accepts the Compose file with the new version; the installation runs; at least `UPDATE_MIN_FREE_MB` (3072) free for Docker; the four images of the release are present — pulled, or loaded from the offline bundle with `SKIP_PULL=1` — **before anything is stopped**; the database schema is not newer than the release (that would be a rollback).
2. **A fresh backup**: the newest successful backup of this project (`backup.sh status --latest`) is younger than `UPDATE_BACKUP_MAX_AGE_HOURS` (24). Otherwise it stops (exit 13); with `--backup` it runs `scripts/backup.sh` first.
3. Stops `worker` and `ocr-worker`; users keep working on the old version during the migration.
4. `baza-wiedzy migrate` in a one-off container of the new release.
5. Writes `APP_VERSION` into `.env` (same file, mode and owner) and starts everything with the new images (`docker compose up -d`, which recreates `app`, `worker` and `ocr-worker` together).
6. Waits for `/ready` to report 5 × `ok` (database, Redis, schema, `worker` with the `preview` queue, `ocr-worker`), at most `UPDATE_READY_TIMEOUT` (180 s).
7. **Checks after the update**: the login page answers, `baza-wiedzy search-probe` (one search through the whole search path; prints a count and a time only), `baza-wiedzy search-check`. A real login with your account stays a manual check (the script has no credentials).

Every line goes to the output and to `logs/update.log` (versions, counts, durations; never secrets, file names or titles), refusals included. `update.sh` also keeps the Compose file of the release it replaced in `logs/releases/<version>/` and its number in `logs/update.previous` for `rollback.sh`. Running it again for the same version repairs an interrupted update and otherwise prints `already at <version> and ready: nothing to do`.

Expected end: `updated 1.1.0 -> 1.2.0 in N s (unavailable about N s); login page, search probe and search-check OK`.

**Unavailability** (measured with `make update-test` on a development machine, synthetic data, no migrations): about 9 s during which the login page through the proxy does not answer, 12 s until `/ready` reports 5 × `ok` (workers included); the whole update 26 s, 29 s with a backup of a small installation. On 20,000 synthetic documents (`make perf-update N=20000`): the update with `--backup` took 144 s (the backup itself about 110 s, done while users keep working), the update with a fresh backup 33 s, the rollback 25 s; the login page was unavailable about 9 s and `/ready` reported 5 × `ok` after 12 s each time, so the outage does not grow with the number of documents. Migrations add their own time, but users keep working on the old version while they run (only the restart is an outage). Tell users before an update; a friendly "update in progress" page from the proxy is in the backlog (ADR-043).

| Exit code | Meaning | What to do |
|---|---|---|
| 0 | Updated, or already at that version | — |
| 1 | Unexpected failure (the message names the line) | Read the output; run again once the cause is fixed |
| 2 | Wrong usage or configuration; Docker or the database does not run | Fix as the message says |
| 5 | A backup, restore, update or rollback of this project runs | Wait, then run again |
| 6 | Not enough disk space for the images | Free space; keep the images of releases with backups (ADR-042) |
| 10 | The database is newer than that release | That is a rollback: `scripts/rollback.sh <version>` |
| 11 | `.env` misses variables of the release (listed by name), or the Compose file is invalid | Add them (meaning and defaults in `.env.example`), run again |
| 12 | Images of the release not available | Check the version, network and `docker login ghcr.io`; offline: `docker load` the bundle |
| 13 | No fresh backup, or the backup made with `--backup` failed | `--backup`, or `scripts/backup.sh` (Backup, Troubleshooting) |
| 14 | The migration failed; the old version still serves users, workers are stopped | Read the error, fix, run again; meanwhile `docker compose up -d worker ocr-worker`; a damaged database: restore the backup from before the update |
| 15 | The new version does not become ready | `docker compose logs app worker ocr-worker`; go back with `scripts/rollback.sh` |
| 16 | Updated and running, a check after the update failed | Login page or search probe: `docker compose logs app`; `search-check`: `reindex-search --missing` (`--all` when the changelog says so) |
| 18 | The files are not release `X.Y.Z`: the checkout is not at tag `vX.Y.Z`, has local changes (`git status` lists them), or the offline release files differ from `RELEASE.sha256` | `git fetch --tags && git checkout vX.Y.Z`; local changes: look at them, then `git stash` or `git checkout -- .` (discards them); offline: unpack the release files again (Offline server) |

Migrations are expand-only (`expand/contract`), so the previous release still runs on the new schema; a release with a migration that is not backward compatible marks it (`contract = True`, ADR-043), says so in its changelog, and then a rollback is refused (only a restore of the backup from before the update helps).

### Rollback

```
./scripts/rollback.sh --dry-run        # back to the release update.sh replaced (logs/update.previous)
./scripts/rollback.sh                  # or: ./scripts/rollback.sh 1.1.0
```

`rollback.sh` uses the images and the Compose file of the older release (kept by `update.sh` in `logs/releases/<version>/`, else from the git tag; `--compose-file` otherwise). It checks the images (pulled before anything stops), that the database is not older than that release (exit 10: that is an update), and asks the **current** release whether a migration in between is marked as contract (exit 17: restore the backup from before the update instead, see Restore). Then it stops the workers, writes `APP_VERSION`, starts everything, waits for `/ready` (the schema check says `ok (schema newer than application)`), runs `search-check` (and `reindex-search --missing` for what differs) and `previews --missing`. Exit codes: 0, 1, 2, 5, 10, 12, 15, 16 as for `update.sh`, 17 contract migration. Measured: 22 s, the login page unavailable about 9 s.

**Limits, honestly**: the database keeps its newer schema and everything written by the newer release. The older release ignores columns and tables it does not know; documents processed by the newer release keep its results (e.g. text extracted by a newer extractor); a document that needs a feature of the newer release behaves as before that release. A rollback is for "the new version does not work", not for undoing data: to return to the state before the update, restore the backup that `update.sh` required. Rollback works to releases from 0.6.0 on (the schema comparison uses functions every release since 0.6.0 has); for older ones follow the steps by hand: stop `worker` and `ocr-worker`, set `APP_VERSION`, `docker compose -f <compose file of that release> --project-directory /srv/baza-wiedzy up -d`.

### Offline server

On a machine with internet access and `docker login ghcr.io` (token with `read:packages`, see First installation), from a checkout of the release tag:

```
git checkout v1.2.0
./scripts/offline_bundle.sh 1.2.0 ghcr.io/rabbit099/baza-wiedzy /tmp/bundle
```

The script takes the image list from `docker-compose.yml` (with the `antivirus` profile; `worker` and `ocr-worker` share one image, listed once), pulls everything for `linux/amd64` and saves it into one file. For version `X.Y.Z` the bundle contains **all** images the server needs:

| Image | Reference |
|---|---|
| app | `ghcr.io/rabbit099/baza-wiedzy-app:X.Y.Z` (digest in the release summary) |
| worker | `ghcr.io/rabbit099/baza-wiedzy-worker:X.Y.Z` |
| db | `ghcr.io/rabbit099/baza-wiedzy-db:X.Y.Z` |
| proxy | `ghcr.io/rabbit099/baza-wiedzy-proxy:X.Y.Z` |
| redis | `redis:8.10.3-alpine@sha256:7958cfbb9d152f87dadfbc89f1b0b15938f0b81ff8982feb327476f4911935c3` |
| clamav (optional profile) | `clamav/clamav:1.5.4@sha256:7054e3f34308c384ea43cd786ea17abf899bd44af40af9f1b099853d7a5c214e` |

Output: `baza-wiedzy-images-X.Y.Z.tar` (about 0.7 GB), `.tar.sha256` and `baza-wiedzy-images-X.Y.Z.txt` (each reference with its image ID), plus the **release files** `baza-wiedzy-release-X.Y.Z.tar.gz` and its `.sha256`: the files of tag `vX.Y.Z` (`git archive`, so exactly the release) with `RELEASE` (version and commit) and `RELEASE.sha256` (a checksum of every file). On an offline server they take the place of the git checkout: `update.sh` refuses (exit 18) release files of another version, changed or missing files and files that are not part of the release; only `.env`, `logs/` and `secrets/` may be added. `scripts/offline_bundle.sh --files-only X.Y.Z <dir>` writes only the release files (no Docker needed).

First installation on an offline server (copy the five files to e.g. `/media/bundle`):

```
sha256sum -c /media/bundle/*.sha256                  # expect: OK for both archives
docker load -i /media/bundle/baza-wiedzy-images-X.Y.Z.tar   # lists 6 "Loaded image" lines
mkdir -p /srv/baza-wiedzy && cd /srv/baza-wiedzy
tar -xzf /media/bundle/baza-wiedzy-release-X.Y.Z.tar.gz --strip-components=1
cp .env.example .env && chmod 600 .env               # then as in First installation, with --pull never
```

Update on an offline server (the old release files are replaced; `.env`, `logs/` and `secrets/` stay):

```
cd /srv/baza-wiedzy
sha256sum -c /media/bundle/*.sha256 && docker load -i /media/bundle/baza-wiedzy-images-X.Y.Z.tar
old="$(awk 'NR == 1 { print $1 }' RELEASE)"           # keep the Compose file of the running release for rollback.sh
mkdir -p "logs/releases/$old" && cp docker-compose.yml "logs/releases/$old/"
sed 's/^[0-9a-f]*  //' RELEASE.sha256 | xargs -d '\n' rm -f -- && rm -f RELEASE RELEASE.sha256 && find . -type d -empty -delete
tar -xzf /media/bundle/baza-wiedzy-release-X.Y.Z.tar.gz --strip-components=1
SKIP_PULL=1 ./scripts/update.sh X.Y.Z --dry-run      # then without --dry-run (Updating)
```

`SKIP_PULL=1` (or the line `SKIP_PULL=1` in `.env`) makes `update.sh` and `rollback.sh` refuse instead of pulling when an image is not loaded. Requirement: Docker Engine with the containerd image store (default for new installations of Docker Engine 29+; check: `docker info -f '{{.DriverStatus}}'` shows `io.containerd.snapshotter.v1`). The digest-pinned `redis` and `clamav` references are resolved from the loaded images only with that store; with the older store `up --pull never` fails with `No such image` for them.

### After changing search configuration

Run `docker compose exec app baza-wiedzy reindex-search --all` (see [search.md](search.md#reindexing)); it prints `Indexed N version(s); removed 0 orphaned; took T s.`, then check with `docker compose exec app baza-wiedzy search-check` (`Search index OK.`).

This applies to every change of the Polish dictionary, the stop-word list, a text-search configuration or the identifier rules of `search/identifiers.py`, including a new `db` image that ships a different `hunspell-pl` version or `polish.stop` (the changelog says so when it happens). Existing `tsv_*` values were computed with the old dictionary and will not match queries processed with the new one until reindexed. Restarting `db` also drops all connections, so every connection loads the new dictionary on first use.

## Backup

`scripts/backup.sh` (Phase 6 stage A, ADR-041) runs on the host, next to `docker-compose.yml`, while the application keeps running. Every run creates `BACKUP_DIR/YYYY-MM-DD_HHMMSS/` (UTC):
- `db.dump.age` — `pg_dump -Fc` of the application database (one consistent snapshot), encrypted with age on the way: the plain dump never touches the disk.
- `files.tar.age` — the original file of every version **in that dump**, plus `/data/storage/.batches/` (upload results and files held as possible duplicates for at most `UPLOAD_BATCH_HOURS`), encrypted the same way. The list of files is read from the dump itself, so the archive matches the database exactly. Not included: `derived/` (page previews: `baza-wiedzy previews --missing` renders them again after a restore), `.incoming/` and `.work/` (unfinished work).
- `manifest.json` — application version (`APP_VERSION`), schema revisions in the database, the db image (name, ID, digest: the full-text indexes depend on the Polish dictionary in that image), counts of documents, versions and files, and the storage keys (random IDs; no file names or titles).
- `SHA256SUMS` — of the three files above.

The directory is written as `.partial-<stamp>/` and renamed only when complete and verified; a directory with a date name is always a whole backup. Files are `0600`, directories `0700`. Expected output (a run on the synthetic data of `make smoke`):

```
2026-12-16T19:32:05Z plan: backup 2026-12-16_193205, database about 8 MB, files 0 MB, free 7235 MB, 2 recipients, remote: not configured
2026-12-16T19:32:05Z database dump
2026-12-16T19:32:05Z database dump: 6 documents, 7 versions
2026-12-16T19:32:06Z file archive
2026-12-16T19:32:07Z backup 2026-12-16_193205 done: 6 documents, 7 versions, 7 files, 0 MB, 2 s
2026-12-16T19:32:07Z prune: kept 1, removed 0 (daily 7, weekly 4, monthly 6)
2026-12-16T19:32:07Z status written (/var/backups/baza-wiedzy/status.json): exit 0, remote not configured
```

| Command | Purpose |
|---|---|
| `scripts/backup.sh` | Make a backup, apply the retention, run the remote copy, write `status.json` |
| `scripts/backup.sh --dry-run` | Only the plan: sizes, free space, recipients, what the retention would remove; writes nothing |
| `scripts/backup.sh verify <dir> [--identity <key file>]` | Checksums and age format; with a private key also decrypts both files and reads them (`pg_restore --list`, `tar -t`, count of originals against the manifest) |
| `scripts/backup.sh prune [--dry-run]` | Apply the retention alone |
| `scripts/backup.sh status [--age-seconds \| --latest]` | Show `status.json`; `--age-seconds` prints the seconds since the last success (monitoring); `--latest` the directory of the last successful backup (used by `update.sh`) |

Options for all commands: `--env-file <file>` (default `./.env`), `--project <name>` (default `baza-wiedzy`), `--compose-file <file>`. Exit codes: `0` done, `1` backup failed, `2` wrong usage or configuration, `3` backup done but the remote copy failed, `4` verification failed, `5` another backup is running, or a restore, update or rollback of the same project (one lock, ADR-043), `6` not enough disk space, `7` inconsistent twice (versions deleted during both attempts; run again later). The output contains counts, sizes and durations only — never file names, titles or secrets.

**Consistency while the system runs.** The dump is a snapshot; originals never change after upload, and every version in the dump must have its file in the archive. A version uploaded during the backup is simply not in it. A version deleted permanently during the backup (after the dump, before its file was archived) would make the backup restore a version without a file: such a backup is **inconsistent** and discarded, and the whole backup is made again at once (`retrying once: a new dump without the deleted versions`); if versions are deleted during the second attempt too, the run ends with exit code 7 and `status.json` says `"last_message": "inconsistent: N versions deleted during the backup"` — run it again later. A missing original of a version that **still exists** is something else: damaged storage, exit code 1 with the document and version IDs (see Troubleshooting).

**Existing backups are never at risk.** A run writes beside the existing backups (`.partial-<stamp>/`), verifies the result and only then renames it; the retention runs only after that. A failed, inconsistent or interrupted run (even `kill -9` or a power cut) leaves every existing backup as it was; its `.partial-*` directory is no backup and is removed by the retention a day later. So a second backup of the same day replaces the first one only once it is complete and verified.

### Keys and encryption

Backups are encrypted with [age](https://age-encryption.org/) (Debian/Ubuntu package `age`, ADR-015, ADR-041) for **two recipients**: the administrator's key and a spare key kept separately (for example printed or on a USB stick in a safe, in another building). Either private key alone decrypts every backup. The private keys are **never** on the server; the server holds only the public keys.

```
sudo apt-get install age                          # on the server (only the public keys go there)
age-keygen -o admin.key                           # on the administrator's computer; prints "Public key: age1..."
age-keygen -o spare.key                           # the spare key, then store it offline
sudo install -d -m 700 /etc/baza-wiedzy
age-keygen -y admin.key  | sudo tee    /etc/baza-wiedzy/backup-recipients.txt
age-keygen -y spare.key  | sudo tee -a /etc/baza-wiedzy/backup-recipients.txt
sudo chmod 600 /etc/baza-wiedzy/backup-recipients.txt
```

`backup.sh` refuses a recipients file with fewer than two different keys. Test both private keys once after setting up and after every key change: `scripts/backup.sh verify <newest backup> --identity admin.key`, then the same with `spare.key`.

**Losing a key.** One key lost or exposed: (1) create a new key pair, (2) replace the old public key in `backup-recipients.txt`, (3) run `scripts/backup.sh` at once and verify the new backup with both private keys, (4) if the key was **exposed** (not only lost), treat the backups encrypted for it as readable by others: delete them (locally and at the remote copy) once the new ones exist, and tell the IOD. **Both** keys lost: no existing backup can be read by anybody — make a new key pair (two keys), a new backup immediately, and from then on the older backups are useless.

**Secrets are not in the backup.** `.env` holds the secrets of the installation; it is kept separately (password manager or an encrypted copy offline, updated after every change). Names and what losing them means:

| Name in `.env` | When it is lost |
|---|---|
| `SECRET_KEY` | Signs the CSRF tokens only (sessions are stored on the server): set a new one (at least 32 characters, see the comment in `.env.example`) and restart `app`; open forms must be reloaded once. |
| `POSTGRES_PASSWORD`, `APP_DB_PASSWORD` | Set new ones in `.env` and in the database (`ALTER ROLE … PASSWORD`, through `docker compose exec db psql -U postgres`); a restore onto a new machine uses the new ones. |
| `REDIS_PASSWORD` | Set a new one and `docker compose up -d redis app worker ocr-worker` (Redis holds only the queue). |
| `LDAP_BIND_PASSWORD` (or the file in `LDAP_BIND_PASSWORD_FILE`), `LDAP_CA_FILE` | Ask the AD administrator for a new service account password / the CA certificate; until then only the local break-glass admin can log in. |
| The break-glass admin password (not in `.env`) | `docker compose exec app baza-wiedzy create-admin <name>` resets it (asks twice). |
| The age private keys (not in `.env`) | See "Losing a key" above. |

### Configuration and schedule

The script reads only these lines of `.env` (it never sources the file; the environment wins): `BACKUP_DIR` (default `/var/backups/baza-wiedzy`; never inside the project directory), `BACKUP_AGE_RECIPIENTS` (default `/etc/baza-wiedzy/backup-recipients.txt`), `BACKUP_REMOTE_CMD`, `BACKUP_KEEP_DAILY` / `_WEEKLY` / `_MONTHLY` (7 / 4 / 6), `BACKUP_MIN_FREE_MB` (1024), `BACKUP_NICE` (10), and `APP_VERSION` for the manifest.

**Retention**: the newest backup of each of the last 7 days, of each of the last 4 ISO weeks and of each of the last 6 months is kept (one backup can count for all three), so at most 17 backups and backups up to about 6 months old. A second backup on the same day replaces the first one, after it is complete and verified (see above). Interrupted runs (`.partial-*` older than a day) are removed too.

**Copy off the machine** (`BACKUP_REMOTE_CMD`): after a successful backup and the retention, the command runs through `sh -c` with `$1` = the new backup directory and `$2` = `BACKUP_DIR`. The recommended hook mirrors `BACKUP_DIR` over SSH with `rsync`, so the remote copy follows the same retention:

```
BACKUP_REMOTE_CMD='rsync -a --delete --exclude ".*" -e "ssh -i /root/.ssh/backup_ed25519" "$2"/ backup@backup-host.example.org:baza-wiedzy/'
```

Use a dedicated SSH key that can write only to that directory on the backup host. Without `BACKUP_REMOTE_CMD`, backups live only on the same server — that is **not** a sufficient backup, and `status.json` says `"remote": "not configured"`. A failing hook gives exit code 3 (the local backup is kept); its error output is in `BACKUP_DIR/.remote.err`.

**Disk space**: one backup is about the size of the originals plus the compressed dump (smaller than the database: indexes are rebuilt at restore, not stored). Before it starts, the script checks that the estimated size plus `BACKUP_MIN_FREE_MB` is free (otherwise exit code 6, nothing written). With the default retention the local `BACKUP_DIR` holds up to 17 backups: plan 17 × (originals + dump), or keep `BACKUP_DIR` on a separate disk.

**Load**: `pg_dump` and `tar` run with niceness `BACKUP_NICE` and I/O class "idle", `pg_dump` with one process; on the synthetic data of `make smoke` a backup takes 2–3 seconds.

**Night window (recommended).** The backup does not block searching, but it slows it down while it runs. Measured with `make perf-backup N=20000` (2026-12-16; synthetic corpus, 25,532 versions, 5.7 GB of files; development machine with an NVMe disk; four people searching at the same time, 800 searches without and 1,105 during the backup): the backup took 125 s; search p50 211 ms → 235 ms and **p95 479 ms → 579 ms** during the backup, above the target of 500 ms (CLAUDE.md section 10). Schedule the backup outside working hours (the example below: 02:15). A backup by hand during the day (e.g. before an update) is fine: searches get about 100 ms slower for the two minutes it takes. Repeat the measurement on the production server before going live: `make perf-backup N=20000` starts its own synthetic projects beside the installation and never touches its data (needs about 3 × 6 GB free and a quiet hour); the time grows with the volume of files. The timer of the schedule (Schedule and log rotation) runs it at that time; cron is the alternative.

### Checking a backup and monitoring

`BACKUP_DIR/status.json` is rewritten atomically after every run (also failed ones):

```
{
  "last_run_at": "2026-12-16T02:21:50Z",
  "last_exit_code": 0,
  "last_message": "ok",
  "last_success_at": "2026-12-16T02:21:50Z",
  "last_success_epoch": 1797387710,
  "last_success_dir": "2026-12-16_021500",
  "last_success_size_bytes": 247836,
  "remote": "ok",
  "app_version": "0.7.0"
}
```

For Zabbix (Monitoring, Zabbix): `backup_age_seconds` of `scripts/monitor.sh` (the same as `scripts/backup.sh status --age-seconds`; alarm above 93600 s = 26 hours) and `backup_last_exit_code` ≠ 0 (3: `remote` ≠ `ok`). Once a month verify the newest backup with a private key on the administrator's computer (`verify … --identity`); `make restore-test` (CI on every tag) restores a synthetic installation automatically (Restore).

**Deleted documents in backups** (ADR-038): a permanent deletion removes the data from the database and the `storage` volume at once, but every backup taken before it still contains the document until that backup is rotated away (with the default retention up to 6 months, at the remote copy as long as its own retention). For a GDPR/RODO erasure request tell the requester (or the IOD) this period; deleting single documents from a backup is not supported. After a restore of an older backup, delete such documents again (the audit log lists `document.delete` and `document.version_delete` with their IDs). Audit entries are kept; their retention is open question 2 in decisions.md.

Not in the backup on purpose: Redis (only the job queue; after a restore unfinished work is found again, see Restore), page previews, `.env` and the age private keys (above), Caddy's certificates (`caddy-data`, issued again or copied from the internal CA), the ClamAV database.

## Restore

`scripts/restore.sh` (Phase 6 stage B, ADR-042) restores a backup of `backup.sh` into an **empty** installation: a new machine, or a separate Compose project on the same machine (`--project`, with its own env file: other `DOCKER_SUBNET`, `BACKEND_SUBNET`, `PROXY_IP` and ports). It never overwrites a running installation.

```
scripts/restore.sh <backup dir> --dry-run [--env-file F] [--project P]        # the plan and every check, no change
scripts/restore.sh <backup dir> --identity <age private key> [--env-file F] [--project P]
```

Options: `--env-file` (default `./.env`, the env file of the **target**), `--project` (default `baza-wiedzy`), `--compose-file`, `--force-overwrite` (the target has data: its database, files and queue volumes are removed first; only while none of its services runs), `--any-db-image` (see below).

What it does, in this order (it stops at the first failure):
1. **The backup**: checksums and encryption (`backup.sh verify`); reads `manifest.json`.
2. **The target**: refuses when the backup does not fit the release in the target's `APP_VERSION` — another schema (the manifest's revisions against the migrations inside the **app image** of that release; neither git nor `logs/releases/` is needed) or another db image (ID or digest from the manifest: the full-text index depends on the Polish dictionary in the image). Refuses a target with data (exit 8) unless `--force-overwrite`, and a target with data whose `app`, `worker`, `ocr-worker` or `proxy` runs **always** (exit 9) — so a dev or production stack is never overwritten by a wrong `--project`.
3. **Database**: `pg_restore` in one transaction, objects owned by the target's `APP_DB_USER` (the target may have other passwords and secrets than the source).
4. **Files**: the archive into the `storage` volume.
5. `baza-wiedzy migrate` (expected: nothing to do).
6. `baza-wiedzy storage-cleanup --dry-run` — the brake: a version without its original file stops the restore (the files were not restored); then `storage-cleanup`, which removes again the file of a version deleted before the backup if the archive brought it back.
7. **Reconciliation** (the Redis queue is not in the backup): `baza-wiedzy reprocess --after-restore` queues every version that was waiting or being processed when the backup was made, and every interrupted OCR (no worker runs yet, so nothing is "in progress" any more); `search-check`, and `reindex-search --missing` for what differs (index refreshes that were only in the queue, e.g. a title changed just before the backup); `previews --missing` (previews are not in the backup).
8. Starts every service, waits for `/ready` (at most 3 minutes) and compares the counts of documents, versions and files with the manifest.

Expected end of the output: `restored into project <P>: N documents, N versions, N files, /ready ok, N s`. Exit codes: `0` restored, `1` failed (fix the cause, then run again with `--force-overwrite`), `2` wrong usage, `4` the backup does not verify, `5` a backup, restore, update or rollback of this project runs (one lock, ADR-043), `8` the target has data, `9` the target runs and has data (never overwritten), `10` the backup is from another release. The output holds counts, durations and random IDs only.

**A backup from another release** (exit 10): restore it with the release of the manifest (`"app_version"`: set `APP_VERSION` to it in the target's `.env`), then update to the current release with `scripts/update.sh`. `--any-db-image` restores despite another db image (the schema must still be the same) and rebuilds the whole search index (`reindex-search --all`); use it only when the image of that release is gone. The scripts may be newer than the release of the backup: 0.6.0 has no commands for a restore (they came with 0.7.0), so `restore.sh` does those steps itself and says so in its output; releases before 0.6.0 cannot be restored with it. To keep that from happening: never delete images (GHCR, `docker image prune`) or offline bundles of a release that a kept backup may come from — up to 6 months back with the default retention (ADR-042).

**RTO** (time from the start of `restore.sh` to a working installation, measured on 20,000 synthetic documents, see Restore test): **about 3 minutes** for 20,000 documents with 25,532 files of 5.7 GB (183 s on a development machine with an NVMe disk: database 76 s, files 68 s, the rest under 40 s; it grows mainly with the volume of files). Page previews are queued and rendered after `/ready`, in the background (`make perf-preview`: about 0.3 s per page with one CPU, so hours for 20,000 PDFs of many pages); the system is usable before that, previews appear gradually. On the same data a backup took 125 s and 5.8 GB (the dump 38 MB); search p95 with four people searching at the same time was 479 ms without a backup and 579 ms during it (p50 211 → 235 ms). Add the time to get the machine, Docker and the backup copy itself.

### Restore onto an empty machine (runbook)

1. A Linux server with Docker Engine and the Compose plugin (same as "First installation"), `age` (`sudo apt-get install age`) and `util-linux` (`flock`).
2. The repository at the release tag of the backup (`git clone … && git checkout v<app_version>`; `app_version` is in `manifest.json`, readable without a key). For a backup of **0.6.0** check out `v0.7.0` instead: the tag v0.6.0 has no `scripts/restore.sh`; `APP_VERSION` stays `0.6.0`. No earlier `update.sh` run and no `logs/` from the old machine are needed.
3. `.env` from the separate secure copy (deployment-operations.md, Backup: secrets are not in the backup). A new machine may get new passwords; `APP_VERSION` must be the release of the backup. TLS certificates (`TLS_MODE=files`) and `secrets/ldap/` as for a first installation.
4. The backup directory, copied from the remote copy (e.g. `rsync -a backup@backup-host.example.org:baza-wiedzy/<stamp>/ /var/backups/baza-wiedzy/<stamp>/`).
5. A private key (`admin.key`, or the spare key from its separate place), only for this: `scripts/restore.sh /var/backups/baza-wiedzy/<stamp> --dry-run`, then `scripts/restore.sh /var/backups/baza-wiedzy/<stamp> --identity /root/admin.key`.
6. Remove the private key from the machine (`shred -u /root/admin.key`), log in, search for a few known documents, open a page preview, check "Administracja → Dziennik zdarzeń".
7. Schedule the backup on the new machine (Backup) and make a first backup at once.
8. After restoring an older backup: delete again the documents deleted after that backup (the audit log of the old machine lists `document.delete` and `document.version_delete`, if it is still readable).

### Restore test

`make restore-test` (also in CI: on every tag before images are published, and on changes in `scripts/`, `docker/`, `docker-compose*.yml`, `tests/ops/`): builds the images, starts a source project and fills it through the application with synthetic documents (versions, a deleted version, categories, a scanned PDF with OCR, PDF previews, duplicates, a held possible duplicate, three roles), stops its workers and leaves work that exists only in Redis (a waiting upload, an upload "in processing", a title change not yet indexed), makes a backup with generated age keys, checks the refusals (dry run, running source, other schema, missing checksums, other db image, target with data), restores into a second project with other secrets and compares: the search results of three roles (same documents, same order), versions, categories, previews, extracted text and the audit log; the reconciliation (the waiting work processed and found, the index refreshed, previews rendered again, the deleted file removed again); and `--force-overwrite` on the stopped target. Then the same with a stack of release 0.6.0 started by hand from a git worktree (no `update.sh`, no `logs/releases/`): backup and drill with the newer scripts, the drill again as if the installation had been updated since, a restore with 0.6.0 and one with the current release, both compared. Needs the git tag v0.6.0. Expected last line: `Restore test passed: backup N s, restore N s, drill N s, whole test N s`. Locally about 9 minutes without the image build.

`make perf-backup N=20000` (manual) measures backup time and size, search times during a backup and the restore time (RTO) on the synthetic corpus of `make perf` with a file of random bytes per version; results in `perf-results/` (not committed).

## Schedule and log rotation

Phase 6 stage E. Regular work runs from **systemd timers** installed by `scripts/install_schedule.sh` (cron as an alternative, below). Every job uses the operations lock, so a backup, the cleanup, an update and a restore of the same installation never overlap; a job that finds the lock held stops with exit code 5 and runs again at its next time.

| Timer (`<project>-…`) | Default time (`.env` setting, systemd `OnCalendar`) | Runs | Output |
|---|---|---|---|
| `backup` | `SCHEDULE_BACKUP="*-*-* 02:15:00"` | `scripts/backup.sh` | `logs/backup.log`, `BACKUP_DIR/status.json` |
| `storage-cleanup` | `SCHEDULE_STORAGE_CLEANUP="Sun *-*-* 03:30:00"` | `scripts/storage_cleanup.sh` (`baza-wiedzy storage-cleanup` in `app`) | `logs/storage-cleanup.log` |
| `metrics` | `SCHEDULE_METRICS="*:0/5"` | `scripts/monitor.sh collect` (values for Zabbix, Monitoring) | `logs/metrics.json` |
| `restore-drill` (optional, off) | `SCHEDULE_RESTORE_DRILL="Sun *-*-01..07 04:30:00"` (first Sunday of the month) | `scripts/restore_drill.sh` | `logs/restore-drill.log`, `logs/restore-drill.json` |

**Night window**: 02:15 follows the measurement in Backup (searching is slower while a backup runs); the cleanup at 03:30 on Sunday comes after it. Times are set in `.env` (or the environment) and take effect when `install_schedule.sh` runs again. `backup` and `storage-cleanup` catch up after the server was off at that time (`Persistent=true`); the metrics and the restore test do not.

### Installing the timers

```
cd /srv/baza-wiedzy
sudo scripts/install_schedule.sh --dry-run        # renders and verifies the units, lists what it would install
sudo scripts/install_schedule.sh                  # installs and starts the timers (and the logrotate rule)
systemctl list-timers 'baza-wiedzy-*'             # NEXT shows the next run of each timer
```

The units go to `/etc/systemd/system/<project>-<job>.service|.timer` (rendered from `scripts/systemd/*.in` with the installation directory, env file and project), the logrotate rule to `/etc/logrotate.d/<project>`. Before anything is written, the times are checked with `systemd-analyze calendar` and the units with `systemd-analyze verify` (exit code 3, nothing installed). Running it again changes only what differs (`0 change(s)` when nothing does) and is how a new time or a new release's units are applied; `update.sh` does not touch the schedule. `--uninstall` stops and removes the timers, the units and the logrotate rule (logs are kept). Exit codes: 0 done, 1 failure (systemctl, a file not writable), 2 usage or configuration error (also: not root), 3 the units or times do not verify.

Run a job now: `sudo systemctl start baza-wiedzy-backup.service` (waits until it ends; `systemctl status baza-wiedzy-backup.service` shows the exit code; the output is in the log file of the table). `storage_cleanup.sh` takes `--dry-run` (counts only); exit codes 0 done, 1 the cleanup reported a problem (brake, files still failing; see its output and Troubleshooting), 2 configuration error or the app does not run, 5 lock held.

### Periodic restore test (optional)

`scripts/restore_drill.sh` restores the newest backup into a **separate** Compose project (`<project>-drill`) with `restore.sh`, which checks `/ready` and the counts against the manifest, then removes that project again and writes `logs/restore-drill.json` (`last_exit_code`, `last_success_epoch`, `duration_seconds`; monitored in Zabbix). It proves monthly, without a person, that the backups restore. The drill runs the release of the backup (`app_version` in its manifest): right after an update that is still the previous release, so keep its images. Off by default because of its cost and the key it needs:

- **Cost**: a second installation runs for the duration (20,000 documents: about 3 minutes, the RTO measured in Restore) with its CPU and memory; on an 8 GB machine run it at night only (the default time) and not together with an OCR import. Disk: twice the size of the backup plus `RESTORE_DRILL_MIN_FREE_MB` (2048) must be free in Docker's directory, checked first (exit code 6).
- **Key**: decrypting needs an age private key on the server. Create a **separate drill key** (never the administrator's key), add its public key as a further line to the recipients file, and keep the private key in `/etc/baza-wiedzy/restore-drill.key` (root, mode 400; never in `BACKUP_DIR`, never on the backup host). Anyone who is root on the server can then decrypt the backups, but root already reads the live data; the backups on the backup host stay protected.
- **Safety**: the drill project must be named `<name>-drill` and differ from the installation (otherwise exit code 2 before any change); it gets its own subnets (`RESTORE_DRILL_DOCKER_SUBNET`, `_BACKEND_SUBNET`, `_PROXY_IP`), ports bound to `127.0.0.1` only (`RESTORE_DRILL_HTTP_PORT`, `_HTTPS_PORT`), `TLS_MODE=internal` and LDAP off; only containers and volumes labelled with the drill project are removed. It holds the installation's lock (no backup or update meanwhile).

```
age-keygen -o /etc/baza-wiedzy/restore-drill.key && chmod 400 /etc/baza-wiedzy/restore-drill.key   # as root
age-keygen -y /etc/baza-wiedzy/restore-drill.key >> /etc/baza-wiedzy/backup-recipients.txt
scripts/backup.sh                                    # the next backups are encrypted for the drill key too
scripts/restore_drill.sh --dry-run                   # checks and plan
scripts/restore_drill.sh                             # expect: restored into project baza-wiedzy-drill ... drill passed in N s
sudo scripts/install_schedule.sh --with-restore-drill
```

Exit codes: 0 restored and checked, 1 the restore failed (the drill project is removed unless `--keep`; read `logs/restore-drill.log` and treat it like a failed backup), 2 usage or configuration error, 3 no successful backup, 5 lock held, 6 not enough disk space. `make restore-test` runs the same drill on a synthetic installation in CI.

### Cron instead of systemd

`scripts/systemd/cron.example` has the same jobs for `/etc/cron.d/baza-wiedzy` (root, mode 644; adjust the directory). Cron has no catch-up after a powered-off night and no `systemd-analyze` check; the timers are recommended.

### Log rotation

- **Containers**: Docker rotates every service's log itself (`docker-compose.yml`: `json-file`, `max-size 10m`, `max-file 5`, so at most 50 MB per service; a test checks that no service lacks it).
- **Scripts**: `logs/*.log` (`update.log`, `backup.log`, `storage-cleanup.log`, `restore-drill.log`) are rotated by logrotate with the rule installed by `install_schedule.sh`: weekly or above 20 MB, 12 compressed generations, no `copytruncate` (the scripts open the file for every line or run). Check: `sudo logrotate -d /etc/logrotate.d/baza-wiedzy` (dry run; it lists the files it would rotate). The directory is always `logs/` of the installation; the option `--log-dir` of `install_schedule.sh` is only for tests (`update.sh` and `monitor.sh` write to `logs/` too).
- These logs hold versions, counts, durations and random IDs only; never secrets, file names, titles or search phrases (CLAUDE.md section 8; `make smoke` and `make update-test` check it).

## Monitoring

| Endpoint | Meaning |
|---|---|
| `/health` | Process is alive (no dependency checks) |
| `/ready` | Database reachable, Redis reachable, worker heartbeat recent (`worker`: processes consuming the queues `ingestion` and `search`, otherwise `no heartbeat for queue search`; `ocr-worker`: one consuming `ocr`, only with `OCR_ENABLED=true`), schema migrated for the enabled modules. JSON; HTTP 200 when every check is `ok`, otherwise 503 |

Example of a healthy answer (`curl -k https://<PUBLIC_HOSTNAME>/ready`):

```
{"status":"ok","version":"1.0.0","checks":{"database":"ok","redis":"ok","schema":"ok","worker":"ok","ocr-worker":"ok"}}
```

| Check | Value other than `ok` | Meaning and action |
|---|---|---|
| `database` | `unreachable` | `docker compose ps db`, `docker compose logs db`; check `APP_DB_PASSWORD` |
| `redis` | `unreachable` / `authentication failed` | `docker compose ps redis`; `REDIS_PASSWORD` in `.env` differs from the one Redis started with: `docker compose up -d redis app worker` |
| `schema` | `not migrated` / `outdated` / `unknown` | Run `docker compose run --rm app baza-wiedzy migrate`. `ok (schema newer than application)` is normal for a moment during a rollback |
| `worker` | `no heartbeat` | No process of `worker` wrote its heartbeat in the last 60 s: `docker compose ps worker`, `docker compose logs worker`. Uploads stay "oczekuje". `no heartbeat for queue search` or `… preview`: the worker runs with the command of an older `docker-compose.yml` (0.6.0 consumes `ingestion search preview`); take the release's `docker-compose.yml` and `docker compose up -d worker` |
| `ocr-worker` | `no heartbeat` | `ocr-worker` is not running: `docker compose ps ocr-worker`, `docker compose logs ocr-worker`, `docker compose up -d ocr-worker`. Uploads keep working; scans wait "OCR w kolejce". During an update from 0.4.x the old worker still counts for every queue |

`docker compose ps` also shows `worker` and `ocr-worker` as `healthy` or `unhealthy`: their Docker healthcheck (`python -m baza_wiedzy.core.queue`, every 30 s) checks that a worker process in that container keeps its heartbeat (it is written by a separate thread, so a long OCR does not make it unhealthy). Docker does not restart an unhealthy container by itself; a crashed one is restarted (`restart: unless-stopped`). Reason of the last checks: `docker inspect --format '{{json .State.Health}}' <container>`.

Check the queue end to end: `docker compose exec worker baza-wiedzy worker-ping` sends a test job and prints `Worker answered in 0.6 s.` (exit code 0), or `No answer from a worker within 10.0 s.` (exit code 1).

Zabbix: see Zabbix below (items, thresholds and the agent configuration).

Logs are JSON lines, one object per line: `{"ts": "2026-11-12T11:10:39.174+00:00", "level": "INFO", "logger": "uvicorn.access", "message": "10.0.0.5:0 - \"GET /ready HTTP/1.1\" 200", "process": 8}`; errors add `exc` with the traceback. `app` writes to stdout, worker processes to stderr. Exception: the Dramatiq main process of `worker` prints its few start and stop lines in Dramatiq's own text format (`[2026-11-12 11:10:33,910] [PID 1] [MainThread] [dramatiq.MainProcess] [INFO] ...`). `LOG_LEVEL` sets the level (default `INFO`). Compose sets Docker log rotation (`max-size 10m`, `max-file 5`). Read them with `docker compose logs -f app worker ocr-worker`; filter with `jq`, for example `docker compose logs --no-log-prefix app | jq -R 'fromjson? | select(.level=="ERROR")'`.

### Zabbix

Two sources, so the Zabbix agent needs neither Docker nor root: `/ready` is asked over HTTPS through the proxy (the path users take), everything else is read from `logs/metrics.json`, written every 5 minutes by the `metrics` timer (`scripts/monitor.sh collect`, root; numbers only, mode 644). Values that no longer arrive are an alarm of their own (metrics age). Host names, addresses and passwords below are placeholders.

**1. `/ready` (HTTP agent item on the Zabbix server or proxy).** URL `https://<PUBLIC_HOSTNAME>/ready`, "Retrieve mode: Body", "Required status codes: 200,503" (503 is an answer with content, not a failure of the item), with the internal CA in the Zabbix trust store. The **HTTP status** alone says "ready or not"; the **body** says which check failed. Dependent items with preprocessing "JSONPath": `$.status` and `$.checks.database`, `$.checks.redis`, `$.checks.schema`, `$.checks.worker`, `$.checks["ocr-worker"]`. A second HTTP agent item with "Retrieve mode: Headers" or the status code only (`ready.http`) feeds the main trigger.

**2. Agent items** from `/etc/zabbix/zabbix_agent2.d/baza-wiedzy.conf` (agent 2; the same lines work for the classic agent in `zabbix_agentd.d/`):

```
# Baza Wiedzy: values of scripts/monitor.sh (logs/metrics.json, written by the metrics timer)
UserParameter=bazawiedzy.metric[*],/srv/baza-wiedzy/scripts/monitor.sh get "$1"
```

The agent user only needs to read `/srv/baza-wiedzy/logs/metrics.json` and run the script (both are world-readable by default). Test on the server: `sudo -u zabbix /srv/baza-wiedzy/scripts/monitor.sh get ready_ok_checks` → `5`; `zabbix_agent2 -t 'bazawiedzy.metric[backup_age_seconds]'`. `monitor.sh get` refuses values older than 15 minutes (the item turns "not supported", so a stopped timer is seen); `scripts/monitor.sh keys` lists every key with its value.

**3. Items and triggers** (suggested thresholds; adjust after a few weeks of real values):

| Item (key) | What | Trigger (severity) |
|---|---|---|
| `ready.http` (HTTP agent) | HTTP status of `/ready` through the proxy | ≠ 200 for 3 checks in a row, 1-minute interval (High); no data 5 minutes (High: proxy or server down) |
| `ready.checks.*` (dependent, JSONPath) | text of each of the 5 checks | any value not starting with `ok` (shown in the problem name; follow the table above) |
| `bazawiedzy.metric[ready_ok_checks]` | the same from inside (`app` container) | < 5 for 10 minutes (High) while `ready.http` works: the proxy path is fine, a check fails |
| `bazawiedzy.metric[metrics_age_seconds]` | age of `metrics.json` | > 900 (Warning: the metrics timer does not run, `systemctl status baza-wiedzy-metrics.timer`) |
| `bazawiedzy.metric[backup_age_seconds]` | seconds since the last successful backup | > 93600 = 26 h (High); -1 = none yet |
| `bazawiedzy.metric[backup_last_exit_code]` | exit code of the last run | ≠ 0 (High; 3 = only the copy off the machine failed: Warning) |
| `bazawiedzy.metric[restore_drill_age_seconds]` | only with the restore test | > 3110400 = 36 days (Warning); `restore_drill_last_exit_code` ≠ 0 (High) |
| `bazawiedzy.metric[disk_docker_free_percent]` | free space where the volumes live (database, files, queue) | < 20 % (Warning), < 10 % (High) |
| `bazawiedzy.metric[disk_backup_free_percent]` | free space in `BACKUP_DIR` | < 15 % (Warning: the next backup may stop with exit code 6) |
| `bazawiedzy.metric[disk_logs_free_percent]` | free space for `logs/` | < 10 % (Warning) |
| `bazawiedzy.metric[size_derived_bytes]` | page previews in `derived/` | no trigger; graph (grows with PDF versions and `PREVIEW_MAX_PAGES`, removed with their version; ADR-039) |
| `bazawiedzy.metric[size_originals_bytes]`, `[size_database_bytes]`, `[size_logs_bytes]` | growth | no trigger; graph, for capacity planning |
| `bazawiedzy.metric[queue_ocr_waiting]` | scans waiting for OCR | > 50 for 2 h (Warning: OCR slower than uploads; normal during an import) |
| `bazawiedzy.metric[queue_preview_waiting]` | previews waiting | > 500 for 2 h (Warning) |
| `bazawiedzy.metric[queue_search_waiting]`, `[queue_ingestion_waiting]` | index refresh, parsing | > 100 for 30 minutes (Warning: `worker` stuck or stopped) |
| `bazawiedzy.metric[queue_<q>_dead]` (each queue) | messages Dramatiq gave up on | > 0 (Warning: `docker compose logs worker ocr-worker`; the versions show the error in the UI) |
| `bazawiedzy.metric[queue_<q>_unfinished]`, `[queue_<q>_retrying]` | waiting + in progress; delayed retries | no trigger; graph |

Searches, phrases, file names and user names are never part of these values (CLAUDE.md section 8).

## Document processing (operator guide)

What runs where: the web application (`app`) stores uploads and enqueues them; the `worker` extracts text in the background; `ocr-worker` recognises scanned pages. Details and rules: [ingestion-and-ocr.md](ingestion-and-ocr.md).

**Start and migrations.** Order on a new server and in development: start the stack (`docker compose up -d` / `make up`), then migrate (`docker compose run --rm app baza-wiedzy migrate` / `make migrate`). A worker that starts before the migration logs `worker startup: waiting for database migrations` once a minute and does its startup work afterwards: removes leftover temporary directories, re-enqueues waiting versions, recovers stuck ones, delivers undelivered events.

**Statuses** shown on "Moje dokumenty" and on the document page:

| Status | Meaning | What to do |
|---|---|---|
| oczekuje | queued | nothing; if it stays: is the worker running (`docker compose ps`)? |
| przetwarzanie | an attempt is running | nothing; after `INGEST_STALE_MINUTES` (30) without progress it is recovered at the next worker start or with `baza-wiedzy reprocess --stuck` |
| gotowe | text extracted | — |
| wymaga OCR | text pages extracted and searchable, at least one scanned page waits for OCR; a second badge says where: "OCR w kolejce", "OCR w toku", "OCR wstrzymany (duży dokument)", "OCR nieudany", "OCR pominięty (za dużo stron)", "OCR nieuruchomiony" | queued/running: nothing (is `ocr-worker` running?); on hold: "Uruchom OCR" when the server is quiet; failed: read the message, "Uruchom OCR ponownie"; not started (documents from before 0.5): `baza-wiedzy ocr --pending` |
| błąd | permanent error (damaged, password-protected, unknown encoding, limit) or transient errors in every attempt | the message on the page says which; fix the file and upload again, or "Przetwórz ponownie" after fixing the cause |

**Retries**: only transient errors (database, Redis, time limits), up to `INGEST_MAX_ATTEMPTS` (3), after 30 s, 60 s, 120 s… (at most 600 s). Permanent errors are not retried.

**LibreOffice (DOC)**: one conversion at a time per worker container, at most `LIBREOFFICE_TIMEOUT_SECONDS` (120 s) and `LIBREOFFICE_MEMORY_MB` (1 GB) each; PDF parsing runs in a child process too (`INGEST_CHILD_*`). Neither the worker nor these processes can reach the internet (ADR-024).

**Memory of the worker**: measured with 2 processes 173 MiB idle, below 0.5 GB under load. Rule: `WORKER_MEMORY_LIMIT` ≥ 1.4 GB + 0.6 GB × `WORKER_PROCESSES` (default 2 processes, 2 GB). More processes than CPU cores do not help.

**OCR** runs in the service `ocr-worker` (same image as `worker`, `dramatiq … --queues ocr --processes 1 --threads 1`), the ordinary `worker` consumes only the queues `ingestion` and `search`: an upload is processed at once even while a long OCR runs. **Index refresh** (ADR-036): after "Opublikuj tę wersję" or a title edit the worker re-indexes the document from the queue `search`, which it takes before any waiting extraction. The refresh normally finishes within a second; while the worker is busy (a bulk upload) it waits only for the extraction each worker process is running, so a few seconds (measured 2026-12-10 with 2 worker processes and about 150 DOC files waiting: median about 1 s, at most 4.2 s). Until then a restored older version is not found by search (a newly published latest version is found at once). If it stays missing, the refresh message was lost: `docker compose exec app baza-wiedzy search-check`, then `reindex-search --missing`. One OCR document at a time, `OCR_JOBS` Tesseract processes inside it, container limits `OCR_MEMORY_LIMIT` (2g) and `OCR_CPUS` (2); internal network only. Small scans (up to `OCR_AUTO_MAX_PAGES`, 30 pages) start by themselves, shortest first; larger ones wait for "Uruchom OCR". Its log lines: `ocr: start version=… pages=…`, `ocr: done version=… pages=… recognised=… left=… seconds=…`, `ocr: failed version=… reason=timeout`; never text. Stopping `ocr-worker` (`docker compose stop ocr-worker`) only pauses OCR: queued documents wait, uploads keep working; at its next start messages lost meanwhile are sent again.

**Commands** (in the `app` container: `docker compose exec app baza-wiedzy …`):

| Command | Effect | Expected output |
|---|---|---|
| `reprocess <document or version ID> …` | process again (audited `document.reprocess`) | `Queued for processing again: 1; skipped (busy): 0.` |
| `reprocess --failed` | every version with status "błąd" | same, with the count |
| `reprocess --stuck` | stuck and waiting versions back to the queue (no audit) | `Stuck versions: 0 queued again, 0 failed (no attempts left); waiting versions queued again: 0.` |
| `reprocess --after-restore` | after a restore (`restore.sh` runs it before the workers start): every waiting, interrupted or queued attempt back to the queue at once, OCR included (no audit) | the line of `--stuck`, then `OCR: 0 queued again, 0 failed …; previews queued again: 0.` |
| `events redeliver` | deliver undelivered events, remove old delivered ones | `Events delivered: 0, failed: 0, still undelivered: 0; old delivered entries removed: 0.` |
| `ocr --pending [--max-pages N]` | start OCR of every version "wymaga OCR" never started or on hold (for example documents from before 0.5), only up to N scanned pages with `--max-pages`; audited `document.ocr_request` (`source: cli`); there is no automatic wave after an upgrade | `Queued for OCR: 3; nothing to do: 0.` and `Left out (more scanned pages than --max-pages 30): 1.` |
| `ocr <document or version ID> …` | start OCR of these documents (on hold, failed, never started) | `Queued for OCR: 1; nothing to do: 0.` |
| `ocr <ID> … --ignore-page-limit` | start OCR of documents "OCR pominięty (za dużo stron)" (more than `OCR_MAX_PAGES` scanned pages); that attempt ignores the limit (it is still bound by `OCR_TIMEOUT_SECONDS`: raise it for very long documents). No button in the UI on purpose; audited `document.ocr_request` with `source: cli_override` | `Queued for OCR: 1; nothing to do: 0.` |
| `previews --missing [--failed]` / `previews <document or version ID> …` | render page previews of PDF versions in the worker: every latest and published PDF version without one (after an import, after a restore — previews marked ready whose files are missing count as without one —, or after switching `PREVIEW_AUTO` on; `--failed` also failed and skipped ones), or the given documents and versions (also again) | `Queued for preview: 12; nothing to do (not a PDF, already done or waiting): 3.` |
| `storage-cleanup [--older-than HOURS] [--orphans-older-than HOURS] [--remove-many-orphans]` | remove files of interrupted uploads (`.incoming/`, older than HOURS, default 1), expired upload batches with their undecided possible duplicates (`.batches/`, older than `UPLOAD_BATCH_HOURS`, 24), files of deleted versions whose removal failed (`doc_file_deletions`, ADR-038) and originals that no version refers to (older than `--orphans-older-than`, default 24 hours, at least 1; a file just stored by an upload whose transaction has not committed yet is always younger). More than max(10, 1% of all originals) unreferenced originals are **not** removed (usually a wrong `DATABASE_URL` or a database restored without its files): check, then repeat with `--remove-many-orphans`. Exit code 1 when something could not be removed or the brake stopped | `Removed 0 orphaned incoming file(s) from /data/storage/.incoming.`, `Removed 0 expired upload batch(es) from /data/storage/.batches (older than UPLOAD_BATCH_HOURS=24).`, `Files of deleted versions removed: 0; still failing: 0.`, `Originals that no version refers to: 0 of N; removed 0.` |
| `storage-cleanup --dry-run` | what would be removed, nothing removed; also counts versions without their original file (exit 1 when there are any, or too many orphans) | `Dry run: nothing is removed.` … `Versions without their original file: 0 of 11.` |
| `schema-compare REVISION …` | compare migration revisions (e.g. `schema_revisions` of a backup manifest) with the migrations of this release; no database (`restore.sh` makes the same comparison) | `same` (or `older`, `newer`), `code heads: …` |
| `rollback-check HEAD …` | can the release with these script heads run on this schema? Run in the current image by `rollback.sh`; no database; exit 3 when a migration in between is marked `contract = True` | `Revisions newer than the target: 0` … `The target runs on this schema (expand-only migrations).` |
| `search-probe` | one search over every document through the whole search path (`update.sh` after an update); prints a count and a time, never the query | `Search probe: 12 result(s), 85 ms.` |
| `search-check` | compare the search index with the extracted text (identifiers only; exit 1 on a difference) | `Extracted versions: 26` … `Search index OK.` |
| `reindex-search --missing` | index what `search-check` reports, remove orphaned rows | `Indexed 1 version(s); removed 0 orphaned; took 0.2 s.` |
| `reindex-search --all` | rebuild the whole index (after a dictionary or configuration change) | the same line with the total |
| `reindex-search --document ID` | one document again | the same line |
| `categories list` | categories with their number of documents, Polish order | `<ID>      12  Umowy` … `12 category(ies).` |
| `categories assign --category NAME [--category …] (--document ID … \| --ids-file FILE)` | add categories to many documents (e.g. after an import; `--ids-file -` reads stdin, one ID per line, `#` comments); `--create-missing` creates unknown categories, `--remove` removes instead; unknown documents stop it before any change; audited `document.categories_change` per changed document (actor `cli`) | `Categories assigned to 120 document(s); 0 already as requested.` |

**Search.** After an upgrade to 0.4.0 one worker process indexes every document processed earlier at its first start (log line `search: indexed N version(s) missing from the index`; the other processes log `search: startup indexing runs in another worker process; skipped here`; for 200 documents a few seconds); `search-check` must then print `Search index OK.`. New documents are indexed right after processing. Publishing, unpublishing, archiving and restoring need no reindex. Each search writes one log line with counters only (`search: results=… duration_ms=…`), never the phrase. A search slower than `SEARCH_TIMEOUT_MS` is shown by date instead of relevance (`fallback=yes` in the log); if this happens often, see the performance notes in [search.md](search.md#performance-target).

Samples for checking a server or a new version by hand: `make probki DIR=<directory>` on a development machine (expected results in `OCZEKIWANE.txt`; search samples in `wyszukiwanie/` with `OCZEKIWANE-wyszukiwanie.txt`).

## Developer commands

Everything goes through the `Makefile` (run from Git Bash on Windows or from a Linux shell). Python 3.12 and the virtual environment are managed by `uv`; run `uv sync --all-extras` once (the `worker` extra holds the document parsers the tests and type checks need; `make lint` and `make test` add it themselves).

**Test data.** Data in the repository is synthetic only. Phone numbers from the range 600 100 xxx, e-mail addresses and hosts in reserved domains (example.com, example.org), tax numbers (NIP) and contract numbers invented. No company names, numbers or fragments from real documents. Real documents and queries for the relevance check stay outside the repository (`make relevance DIR=… QUERIES=…` outside the repository tree).

| Command | What it does |
|---|---|
| `make help` | Lists all commands |
| `make lint` | `ruff`, `mypy`, the module boundary check (`lint-imports`), `make lint-shell` and `make lint-workflows`: actionlint (with shellcheck for `run:` scripts) on `.github/workflows/*.yml`, from its Docker image pinned by digest, so Docker is required. The structure of the workflows and of `dependabot.yml` is also checked without Docker by `tests/unit/test_github_config.py` (`make test`). A YAML error in a workflow makes GitHub reject the whole file and run no job at all ("Invalid workflow file"), so quote any step name that contains `: ` or ` #` |
| `make lint-workflows` | Only the actionlint check of the workflows |
| `make lint-shell` | Only shellcheck on `scripts/*.sh` (from the same pinned actionlint image) |
| `make fmt` | Formats and auto-fixes with `ruff` |
| `make test` | Runs the tests with `pytest` (integration and golden search tests are skipped) |
| `make test-clean` | `make test` of the last commit in a clean git worktree (no `.env`, no `logs/`, no local files), as in CI; run it before every push; expected end: `==> clean worktree: passed, nothing written into it` |
| `make smoke` | Smoke test of the production Compose file: builds the four images (`linux/amd64`), starts `docker-compose.yml` as project `baza-wiedzy-smoke` on ports 18080/18443 with generated secrets, migrates, requires `/ready` = 5 × `ok` and `worker`, `ocr-worker` `healthy` (and `/ready` 503 while `ocr-worker` is stopped), checks the network isolation (`worker` and `ocr-worker` reach db and redis, nothing outside), checks that the app image contains neither bs4 nor soupsieve and the worker has soupsieve >= 4.0, then creates the break-glass admin `smoke-admin` with a generated password and checks through the proxy: admin panel without a session 303, wrong password 401, login 303, `/admin/users` and `/admin/audit` 200, upload of a small text PDF and of a TXT file named `smoke Łódź.txt` (204 each) and waiting until the worker has processed both ("gotowe", at most 2 minutes each), the parts pages 200, publishing the TXT 303, downloading it (same bytes; `application/octet-stream`, `nosniff`, `attachment` with the ASCII and UTF-8 name, `CSP sandbox`), then a unique phrase in a query string, `Referer` and `HX-Current-URL` that must appear in no log of proxy, app, worker and db (and the proxy log must contain no file name and no CSRF token), logout 303. Removes everything at the end. Further: a scan recognised in `ocr-worker` (found, labelled "tekst z OCR", no text in the logs), a scan on hold and "Uruchom OCR", the multi-file form without JavaScript and the upload limits, a new version and its publication, a category assigned to the TXT and found with the category filter and the facet, the preview of the PDF (rendered by the worker within 2 minutes, preview page 200, page image `image/webp` with `private, no-store` and `nosniff`, page 99 404, one audit entry `document.preview`, its file name in no log), version 3 of the TXT deleted permanently (wrong confirmation 422, deletion 303, a second click 303, its download 404, its file gone from the disk, no pending file deletion, one audit entry `document.version_delete` without title or file name, `search-check` clean, its file name in no container log). Expected end: `==> Smoke test passed: /ready 5 x ok, worker healthchecks, network isolation, login, admin panel, TXT, PDF and scan (OCR in ocr-worker; on hold + "Uruchom OCR") processed to "ready", multi-file form without JavaScript and upload limits, publish, search and download, new version and its publication, category filter and facet, hard deletion of a version, PDF preview, no search phrase in logs, logout` (about 2 minutes with cached layers) |
| `make test-db` | Runs the integration and golden search tests in Docker: a throwaway PostgreSQL from `docker/db` on tmpfs and a one-off test runner on a private Compose network (`docker-compose.test.yml`); no port is published. The runner is the target `test` of the worker image (LibreOffice, Tesseract; ADR-023) and runs the markers `integration` and `tools`. Expected end (0.5.0): `326 passed` (nothing skipped: Tesseract and LibreOffice are in the image; about 4 minutes). The first run builds the test image (about 2 minutes) and downloads the Python packages into a Docker volume |
| `make docs-check` | Checks that the English and Polish documentation are consistent |
| `make messages` | Extracts UI strings into `messages.pot` and updates the Polish catalog `messages.po`; then fill in the new `msgstr` entries |
| `make up` / `make down` / `make logs` / `make build` | Start, stop, follow logs and build the Docker stack (needs Docker) |
| `make migrate` | Applies database migrations in the dev stack (`baza-wiedzy migrate` in a one-off `app` container). Expected: `Database schema is up to date (heads: core_0003, documents_0010, ingestion_0002, search_0003).` |
| `make revision branch=<branch> m="text"` | Creates an empty migration file in the branch of the core or a module (`core`, `search`, ...), on the host, no database needed |
| `make shell` | Shell inside the `app` container (needs Docker) |
| `make probki DIR=<directory>` | Writes synthetic sample files for a manual test of every format and error case (TXT cp1250 and cp852, DOCX, DOC, text PDF, scanned PDF, encrypted PDF, EML and MSG with attachments, damaged files) into the directory, with `OCZEKIWANE.txt` listing the expected result of each; the subdirectory `wyszukiwanie/` holds the search corpus (26 Polish and English documents, the same as in the golden search tests, `tests/fixtures/search_corpus.py`) and `OCZEKIWANE-wyszukiwanie.txt` lists their target state (publish, draft, archive) and the queries with the expected documents; runs in the test image (LibreOffice for the DOC) |
| `make perf N=20000` | Search performance on N synthetic documents (manual, never in CI; about 10 minutes for 20,000, an hour for 100,000): a throwaway PostgreSQL with the production settings (`docker-compose.perf.yml`), full index with the real indexer, sizes, query p50/p95, `EXPLAIN (ANALYZE, BUFFERS)`, 10 concurrent searches, evaluation of a dictionary without diacritics. Results in `perf-results/perf-N.md` and `.json` (ignored by git); the current numbers are in [search.md](search.md#performance-target) |
| `make perf-ocr PAGES=50 [BEST=1]` | OCR speed, memory and quality on synthetic scans (manual, never in CI; about 2 minutes per variant for 50 pages): the worker test image with the limits of `ocr-worker` (`OCR_CPUS`, `OCR_MEMORY_LIMIT`, `OCR_JOBS`; override them on the command line), the production OCR command; prints pages per minute for one long document, p50/p95 per document of 1–5 pages, word recall per defect, the largest process and the peak memory of all OCR processes. `BEST=1` also downloads the tessdata_best 4.1.0 models (pol, eng, osd) into `.perf-tessdata/` (ignored by git, prints their SHA-256) and runs the same with them; the image keeps the Debian "fast" models. Results: `perf-results/ocr-<date>.txt` (ignored by git) |
| `make perf-preview DOCS=40` | Page preview cost on synthetic PDFs (manual, never in CI; a few minutes): renders text PDFs of 1–60 pages and scans of 1–8 pages with the production child process, one CPU and 2 GB; prints seconds per document and page, KB per page and per document, and the disk estimate for 1,000 and 20,000 documents. Output also in `perf-results/preview-*.txt` (not committed) |
| `make restore-test` | Restore test (Restore test above; also in CI): backup of a synthetic source project, refusals, restore into a second project, comparison; the same with release 0.6.0 (about 9 minutes without the image build) | `Restore test passed: backup N s, restore N s, whole test N s` |
| `make perf-backup N=20000` | Backup and restore on N synthetic documents (manual, never in CI; about 15 minutes for 20,000): backup time and size, search times during the backup, restore time (RTO); results in `perf-results/` | `# Backup and restore, 20000 synthetic documents` and four lines |
| `make update-test` | Update test (also in CI): the previous release (newest tag before HEAD, built from a git worktree) seeded by its own code, `update.sh` refusals (no fresh backup 13, lock held 5), dry run, update with `--backup` while the login page is probed, the same version again (nothing to do), `rollback.sh`, update again; data, searches of three roles, versions and previews compared after each step (about 3 minutes without building) | `Update test passed: update X -> Y took N s (with the backup), login page unavailable about N s; whole test N s` |
| `make perf-update N=20000` | Update, rollback and update again on N synthetic documents, timed (manual; give `UPDATE_TEST_WORK_DIR` on a disk with about 15 GB free, the backup is written there) | three lines `…: N s; login page through the proxy unavailable N s; until /ready 5 x ok N s` |
| `make relevance DIR=<documents> QUERIES=<file> AS=<user> [TOP=5] [ONLY=1] [OCR=1]` | Relevance check with your own documents and queries on the **local development stack** (`make up` first; the user must exist and may upload). Uploads every file of DIR as a draft of that user (again only if new), waits for processing, runs each query of the file as that user and prints the first TOP results with score, title, file name, where the hit is and a fragment; `ONLY=1` hides other documents the user can see. Query file: UTF-8, one query per line, `#` comments, optional `query => part of the expected title or file name` (OK/MISSING). **The repository is public: DIR and QUERIES must be outside it** (refused otherwise; typical names are in `.gitignore`); never commit, paste or attach the output. Details: [search.md](search.md#golden-tests); it waits for OCR of the scans, marks hits in OCR text "(OCR)", and `OCR=1` starts large scans on hold |
| `make seed-samples` | Reserved for loading synthetic sample documents (not available yet) |

If `make` is not available, run the same tools through `uv run`, for example `uv run pytest`.

Known warnings (harmless, tracked for the monthly dependency review):
- `pytest`: `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead.` Starlette 1.10 announces a change of the HTTP client used by FastAPI's `TestClient`. Tests are not affected; revisit when FastAPI/Starlette document the replacement.
- `pytest`: `DeprecationWarning: tagMap is deprecated` / `typeMap is deprecated` from `ldap3/utils/asn1.py`: ldap3 2.9.1 uses old names of `pyasn1`. Harmless; revisit when ldap3 publishes a fix.
- `make up`: Caddy logs `admin endpoint disabled`, `HTTP/2 skipped because it requires TLS` (for the port-80 redirect server) and `stapling OCSP` (internal certificate). All expected.

Dependencies: versions are pinned in `uv.lock` and only releases older than `exclude-newer` (in `pyproject.toml`) are resolved. Upgrades happen in the monthly dependency review or, for security fixes, as an exception; the procedure is in ADR-015 ([decisions.md](decisions.md)). Dependabot (`.github/dependabot.yml`) opens monthly pull requests for GitHub Actions SHAs, Dockerfile base images and the images in `docker-compose.yml` (only releases older than 14 days), and security pull requests for Python packages. Base images only get patch releases within PostgreSQL 16.x and Python 3.12.x: moving to a new PostgreSQL major version (for example 18) or Python minor version (for example 3.13) is a planned migration with its own ADR and procedure (database dump and restore, a new dictionary spike with the golden search tests, `reindex-search`, dependency review), never a routine update. Dependabot's two-week cooldown does not work for Docker images (the registry gives no publication dates): in the monthly review check each Docker PR by hand (release notes of the new tag, published at least two weeks ago, CI green) before merging.

Security alert for a Python package that Dependabot cannot fix because of `exclude-newer`: (1) assess the exposure (is the vulnerable code reachable in this application? write the conclusion down, ideally as a test); (2) unblock only that package: add it to `exclude-newer-package` in `[tool.uv]` of `pyproject.toml` with a date just after the fixed release, then `uv lock --upgrade-package <name>`; (3) check `git diff uv.lock`: only that package (and, if unavoidable, its direct dependencies) may change; (4) entry under `### Security` in `[Unreleased]` of both changelogs and a line in ADR-015; (5) `make lint test test-db docs-check smoke`; (6) remove the exception at the next monthly review. Example: Dependabot alert #1 (`opentelemetry-api` 1.45.2) in ADR-015.

Local stack: `cp .env.example .env` once and set `SECRET_KEY` to a generated value (the application refuses the placeholder); the other defaults are fine for development. Then `make build` and `make up`. `make up` builds the images locally (`docker-compose.dev.yml`), mounts `src/` into `app`, `worker` and `ocr-worker` and reloads the web server on change. Open `https://localhost`: the certificate comes from Caddy's internal CA, so the **browser shows a certificate warning**; accept it for `localhost` (or import the root certificate: `docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt .`). From the command line use `curl -k https://localhost/`. `http://localhost` answers `301` to `https://localhost/`. On a machine with little memory (for example WSL2, which by default gets half of the host RAM) lower the limits in your development `.env`: `POSTGRES_MAX_CONNECTIONS=20`, `DB_MEMORY_LIMIT=1g`, `WORKER_MEMORY_LIMIT=1536m`, `APP_MEMORY_LIMIT=512m`; check the memory available to Docker with `docker info --format '{{.MemTotal}}'`. The defaults are sized for the server. After the first `make up` run `make migrate`; then `curl -k https://localhost/ready` returns `"status":"ok"` with all five checks `ok`. Create a local admin with `docker compose -f docker-compose.yml -f docker-compose.dev.yml exec app baza-wiedzy create-admin bw-admin` and log in at `https://localhost/login`. In development `app`, `worker` and `ocr-worker` give up after 3 failed starts (`restart: on-failure:3`) instead of restarting forever; `make logs` shows why. The web server reloads on code changes; the worker does not: after changing task code run `docker compose -f docker-compose.yml -f docker-compose.dev.yml restart worker ocr-worker`.

## Troubleshooting

| Symptom | Likely cause | What to check |
|---|---|---|
| `backup.sh` ends with exit code 1, "original files are missing for versions that still exist" | An original was removed or damaged on the `storage` volume (disk error, manual deletion) | The output lists document and version IDs. Open each document in the application (`/documents/<document ID>`): if a newer version exists, delete the broken version; otherwise restore its file from the last good backup (`age -d … files.tar.age \| tar -x` of that one path into a temporary directory, copy it back under the same key). Until then every backup fails: the previous good one stays the newest and is not rotated away |
| `backup.sh` exit code 6, "not enough disk space" | `BACKUP_DIR` disk too full for one more backup | `df -h` on `BACKUP_DIR`; `scripts/backup.sh prune --dry-run`; lower `BACKUP_KEEP_*` or move `BACKUP_DIR` to a bigger disk |
| `backup.sh` exit code 3, `"remote": "failed"` | The remote copy hook failed (network, SSH key, full remote disk) | `cat BACKUP_DIR/.remote.err`; run the hook by hand; the local backup is complete, the next run copies everything again (rsync mirrors `BACKUP_DIR`) |
| `backup.sh` exit code 7, `"last_message": "inconsistent: …"` | Versions were deleted permanently while the backup and its automatic second attempt ran (a big clean-up, an import being undone) | Nothing is damaged and no backup was changed; run `scripts/backup.sh` again when the deleting is over |
| `restore.sh` exit code 9 or 8 | The target project has data (9: and runs) — usually a wrong `--project` or `--env-file` | Check both: a restore beside a running installation needs its own project name and env file. Into an existing installation only after stopping it, with `--force-overwrite` (its data is lost) |
| `restore.sh` exit code 10 | The backup is from another release (schema or db image) | Set `APP_VERSION` of the target to `app_version` from `manifest.json`, restore, then update (Restore) |
| `restore.sh` exit code 1, `image … is not on this machine and cannot be pulled` | The images of the release in `APP_VERSION` are missing (removed, no registry login, offline server) | Check `IMAGE_PREFIX`, `APP_VERSION` and `docker login ghcr.io`, or load the offline bundle of that release; the image is gone for good: `--any-db-image` with a release of the same schema |
| `restore.sh` exit code 1, `cannot read the migrations of release … from image …` | The app image does not start or is older than 0.6.0; the reason is at the end of the message | Run the command given in the message; pull or load the image again |
| `update.sh` or `rollback.sh` stops with an exit code | A check failed or a step did not finish (the output says which and what to do) | The exit code table in Updating; the run is logged in `logs/update.log`. Running `update.sh` again for the same version is safe |
| After an update, `/ready` says `no heartbeat for queue preview` | A worker of the old release still runs (started by hand with an old Compose file) | `docker compose up -d` with the release's files; `update.sh` recreates the workers together with `app` |
| A timer did not run (no new backup in the morning) | Timer not installed or not enabled; the server was off (`backup` catches up at boot) | `systemctl list-timers 'baza-wiedzy-*'` (LAST, NEXT), `systemctl status baza-wiedzy-backup.service` (exit code), `logs/backup.log`; `sudo scripts/install_schedule.sh` again |
| `install_schedule.sh` exit code 3 | A `SCHEDULE_*` time is not valid OnCalendar syntax, or a unit does not verify | The message names it; `systemd-analyze calendar '<expression>'` shows how systemd reads a time |
| Zabbix: the `bazawiedzy.metric[…]` items are "not supported" | `metrics.json` older than 15 minutes (the metrics timer does not run) or missing | `systemctl status baza-wiedzy-metrics.service`; run `sudo scripts/monitor.sh collect` by hand (exit 1 names the value it could not read, e.g. `could not read queue_ocr_waiting` while Redis is down) |
| `restore_drill.sh` exit code 1 | The newest backup did not restore in the drill project | Read the `restore.sh` ERROR line in `logs/restore-drill.log` first: a missing image is not a broken backup (rows above). Otherwise treat it as a broken backup, `scripts/backup.sh verify` the backup with the administrator key, make a new backup; the installation itself is not affected |
| `restore_drill.sh` exit code 6 | Not enough space in Docker's directory for a second installation | Free space; `logs/restore-drill.json` keeps the last success for Zabbix |
| `storage_cleanup.sh` exit code 1 | `storage-cleanup` reported the brake (too many orphans) or files that cannot be removed | See its output in `logs/storage-cleanup.log` and the rows on `storage-cleanup` above |
| `restore.sh` stops at `storage-cleanup --dry-run` with `Versions without their original file: N` | The file archive was not restored completely (disk full, damaged archive) | Free space or take another backup, then run again with `--force-overwrite` |
| `backup.sh` exit code 5 | Another backup, or a restore, update or rollback of the project is still running (or hangs) | `ps aux \| grep -E 'backup\|restore\|update\|rollback'`; a crashed run releases the lock by itself (the lock file `/run/lock/baza-wiedzy-ops-<project>.lock` may stay; it is not the lock) |
| A document is "gotowe" but not found | Not indexed (an event was not delivered), or the user may not see it (draft of someone else, archived, processing failed) | `docker compose exec app baza-wiedzy search-check`; then `reindex-search --missing`; undelivered events: `docker compose exec app baza-wiedzy events redeliver`, `docker compose logs worker \| grep outbox` |
| Search shows "Wyszukiwanie trwało zbyt długo" or "posortowane według daty" | A very general query exceeded `SEARCH_TIMEOUT_MS` | Expected for single very common words; frequent for normal queries: database load (`docker compose exec db psql -U postgres -c 'SELECT count(*) FROM pg_stat_activity'`), memory of `db`; see [search.md](search.md#performance-target) |
| Uploaded files stay "oczekuje" (`pending`) | Worker or Redis down, or the job was lost while Redis was down | `docker compose ps`, `docker compose logs worker redis`; once both run, a worker restart (`docker compose restart worker`) or `docker compose exec app baza-wiedzy reprocess --stuck` enqueues waiting versions again |
| A document hangs in "przetwarzanie" | The worker was killed during an attempt (memory limit, restart) | Wait `INGEST_STALE_MINUTES` and restart the worker, or `docker compose exec app baza-wiedzy reprocess --stuck`; the worker log has the version ID (`docker compose logs worker \| grep <version id>`) |
| "błąd": "Nie rozpoznano kodowania tekstu…" | TXT in a code page other than UTF-8, Windows-1250, ISO-8859-2 (for example DOS CP852) | Save the file as UTF-8 and upload it again (ADR-022) |
| "błąd": "Chwilowy problem…" repeated, then "Przetwarzanie kilka razy nie powiodło się…" | Database or Redis unavailable for longer than the retries, or attempts above `INGEST_TIME_LIMIT_SECONDS` | Fix the cause (`docker compose logs worker`: exception class per version), then "Przetwórz ponownie" or `baza-wiedzy reprocess --failed` |
| "błąd": "Przetwarzanie trwało dłużej niż limit czasu." on a DOC or PDF | LibreOffice or the PDF child process ran out of `LIBREOFFICE_TIMEOUT_SECONDS` / `INGEST_CHILD_TIMEOUT_SECONDS` in every attempt (very large or broken file, overloaded server) | `docker compose logs worker \| grep <version id>` (`IsolationTimeout`); raise the limit in `.env` if the file is legitimate, `docker compose up -d worker`, then "Przetwórz ponownie" |
| "błąd": "…zabezpieczony hasłem…" | Password-protected PDF, DOC or DOCX | Upload a copy without a password; the application never asks for passwords |
| `baza-wiedzy events redeliver` reports failed deliveries | An event handler raises (exception class in the log) | Fix the handler (a bug: report it), run the command again; entries stay until delivered |
| "OCR nieudany": "OCR trwał dłużej niż limit czasu…" | Very large or poor-quality scan, slow server | `docker compose logs ocr-worker` (`ocr: failed … reason=timeout`); raise `OCR_TIMEOUT_SECONDS`, `docker compose up -d ocr-worker`, then "Uruchom OCR ponownie" |
| "OCR w kolejce" never moves on | `ocr-worker` not running or Redis lost the message | `docker compose ps ocr-worker`, `docker compose logs ocr-worker`; `docker compose restart ocr-worker` sends lost messages again |
| "OCR nieudany": "OCR został przerwany…" | `ocr-worker` killed during OCR (out of memory: `docker inspect <ocr-worker container> --format '{{.State.OOMKilled}}'`) | Raise `OCR_MEMORY_LIMIT` or lower `OCR_JOBS`, then "Uruchom OCR ponownie" |
| AD users see "Logowanie kontem firmowym jest chwilowo niedostępne" | Domain controllers unreachable, certificate problem or service account refused (audit `auth.ad_unavailable`, `reason`) | `docker compose logs app \| grep 'Active Directory'`; `docker compose exec app baza-wiedzy ad-check`; for `tls`: `openssl s_client -connect <dc>:636 -CAfile secrets/ldap/ca.pem` and the host name in `LDAP_URI`. The break-glass admin still works |
| `app` exits with `Active Directory configuration: ...` | `LDAP_ENABLED=true` with an incomplete configuration (missing CA file, `ldap://` URI, empty bind DN) | Fix the variable named in the message, or set `LDAP_ENABLED=false` |
| One AD user cannot log in, others can | Wrong password, account disabled or expired in AD, name taken by a local account, name outside `LDAP_BASE_DN` | `docker compose exec app baza-wiedzy ad-check --user <name> --password`; audit `auth.login_failed` `reason`; `docker compose logs app` for `AD login refused` |
| Inflected words are not found | Dictionary not loaded or index not rebuilt | `SELECT ts_lexize('pl_hunspell','faktury');`, run `reindex-search` |
| `/ready` fails after update | Migration not applied | `docker compose run --rm app baza-wiedzy migrate`, then see `update.log` |
| Disk full | Backups or derived files | Check `backups/`, retention settings |
| `could not open dictionary file ".../pl_pl.dict"` | The database runs a plain `postgres` image instead of the project's `db` image | `docker compose images db`; rebuild or pull the `db` image |
| `app` exits with `SECRET_KEY is missing or too weak` | `SECRET_KEY` shorter than 32 characters or a placeholder | Generate a key (see Configuration), put it in `.env`, `docker compose up -d app` |
| "Zbyt wiele nieudanych prób" (HTTP 429) on login | Failed-login lock for the name and/or address | Wait `LOGIN_LOCKOUT_MINUTES`, or `docker compose exec app baza-wiedzy unlock-login --user <name>` / `--ip <address>` |
| `docker compose up`: `Pool overlaps with other one on this address space` | `DOCKER_SUBNET` collides with another Docker network or route | Choose another `DOCKER_SUBNET` and `PROXY_IP` (Configuration) |
| 403 page "Żądanie odrzucone" | Page open for a long time across a `SECRET_KEY` change or a new session, or a blocked cross-site request | Reload the page and repeat the action; the reason is in the log: `docker compose logs app \| grep 'CSRF check refused'` (`missing_token` on every submit of one form = a template bug, report it) |
| Upload ends with "Plik jest większy niż dozwolony rozmiar" or "Pliki są razem większe…" (413), or the proxy page "Za duże żądanie" | A file above `MAX_UPLOAD_MB`, files together above `UPLOAD_MAX_TOTAL_MB`, or `MAX_REQUEST_MB` (proxy) lower than that | Upload in parts, or raise the limits in `.env` (`MAX_REQUEST_MB` = `UPLOAD_MAX_TOTAL_MB` + 1), `docker compose up -d proxy app`. The proxy log has the refusal as `"status":413` for `/documents/upload`. A client that keeps sending after the refusal may see a closed connection instead of the page (curl: exit 92, 55 or 56); browsers with the form's check (JavaScript) do not send such a form at all |
| `storage-cleanup` reports `still failing: N` | The file of a deleted version could not be removed (permissions on the `storage` volume, disk errors); the application log shows `storage: file not removed, kept for storage-cleanup: key=… error=…` | Fix the cause (`docker compose exec app ls -l /data/storage/originals`), then `docker compose exec app baza-wiedzy storage-cleanup` again; the rows stay in `doc_file_deletions` until the file is gone |
| Files accumulate in `/data/storage/.incoming` | Uploads interrupted (browser closed, app restarted) | Harmless; removed after an hour at the next upload, or now: `docker compose exec app baza-wiedzy storage-cleanup` (expected: `Removed N orphaned incoming file(s) ...`) |
| Application refuses to start: `module ... requires ...` | `ENABLED_MODULES` lists a module without one it depends on | Add the required module to `ENABLED_MODULES` in `.env`, or remove the dependent one |

## Security notes for operators

- Only ports 80/443 are published. Database and Redis are not reachable from the network; Redis also requires a password (`REDIS_PASSWORD`).
- `worker`, `ocr-worker`, `db` and `redis` are only on the internal Docker network `backend` (no route to the internet, no name resolution of public names); `app` is on it and on `default` (reached by the proxy, outgoing LDAPS to Active Directory). Healthchecks run inside the containers and are not affected; `scripts/offline_bundle.sh` lists images only and needs no change; the coming `update.sh` (Phase 6) runs `docker compose`, which creates or updates both networks. Check: `make smoke` ("Network isolation"), or on a server `docker compose exec worker python -c "import socket; socket.create_connection(('1.1.1.1', 443), 3)"` must fail with `OSError` (network unreachable).
- Containers run as non-root users: `app`, `worker` and `ocr-worker` as uid 10001, `proxy` as uid 10002 (listening on 8080/8443 inside, no capabilities), `db` and `redis` drop to their own users after start. `app`, `worker`, `ocr-worker` and `proxy` drop all Linux capabilities; all services set `no-new-privileges`.
- Docker logs rotate: at most 5 files × 10 MB per container.
- Logs never contain search phrases, document content, file names or e-mail subjects (ADR-025): the proxy log drops query strings, `Referer`, `HX-Current-URL`, redirect targets, `Content-Disposition` and `X-CSRF-Token`; the application's access log drops query strings; database errors are logged with type and SQLSTATE only. A request therefore shows as `"uri":"/documents?[removed]"` in the proxy log. If you add your own log collection (for example a reverse proxy in front of this one), configure the same; `make smoke` checks it. Browsers keep the addresses of searches in their own history; this is outside the server.
- `.env` and backups contain secrets and personal data; restrict permissions.
- Update the base images regularly (a new release rebuilds them).
- Do not give the application access to `docker.sock`; updates are done from the host.
