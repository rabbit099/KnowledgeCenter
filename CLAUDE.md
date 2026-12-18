# CLAUDE.md — Baza Wiedzy (working name)

Guidance for Claude Code. Read this file at the start of every session. Keep it accurate: if reality and this file disagree, fix this file in the same change.

## 1. Project

Internal company knowledge base. Users upload documents (PDF, DOCX, DOC, TXT, EML, MSG); the system extracts and indexes their text (OCR for scans); users type a phrase and get the documents that contain it, with highlighted snippets.

- Runs in Docker (Compose) on a Linux server. One person (Jakub, IT specialist) builds it with Claude Code and operates it. Everything must be simple to run, update, back up and debug.
- Working name: "Baza Wiedzy". The name is configurable (`APP_NAME`); never hard-code it in code or templates.
- UI language: Polish, through gettext/Babel catalogs (other languages can be added later). Code, comments, commit messages and this file: English. Documentation: English **and** Polish (section 9).
- Scale: about 40 users and about 100 documents at start, plus an import of older documents of unknown size. Design and test for up to 20,000 documents and 100 users.

## 2. MVP scope

Must have:
- Upload of PDF (text and scanned), DOCX, DOC, TXT, EML, MSG. Email attachments are extracted and indexed too.
- OCR for scanned PDFs (Polish + English).
- Full-text search in Polish and English, phrase search, snippets with highlighting, filters.
- Document lifecycle: draft → published → archived, with versions.
- Admin module: users, roles (admin can create new roles and assign permissions), categories, audit log, settings.
- Login through Active Directory (LDAP over TLS) plus one local break-glass admin.
- Default roles: Admin, Publisher, Reader.
- Audit log (GDPR/RODO): who uploaded, published, downloaded, deleted, changed permissions, logged in.
- Update mechanism (`scripts/update.sh`, `scripts/rollback.sh`), backup and restore scripts, health endpoints.

Out of scope unless explicitly requested: SSO/Kerberos, per-category access control lists, semantic/AI search, UI in other languages, editing documents in the browser, comments, self-update from the web UI, OCR of standalone image files.

## 3. Stack (decided — change only through an ADR in `docs/en/decisions.md`)

| Area | Choice |
|---|---|
| Language | Python 3.12, dependency management with `uv`, `pyproject.toml` |
| Web | FastAPI + Jinja2 + HTMX (server-rendered, no SPA, no Node build step if avoidable) |
| DB access | SQLAlchemy 2.x (sync) + psycopg 3, Alembic migrations |
| Database | PostgreSQL 16 (custom image with the Polish Hunspell dictionary), extensions `pg_trgm`, `unaccent` |
| Queue | Dramatiq + Redis (parsing in the `worker` service, queue `ingestion`; index refresh in the same processes, queue `search`, ADR-036; page previews there too, queue `preview`, ADR-039; OCR in `ocr-worker`, queue `ocr`; ADR-033) |
| PDF text | pypdfium2 (per page); page previews also pypdfium2, encoded to WebP by Pillow (ADR-039) |
| OCR | OCRmyPDF + Tesseract (`pol` + `eng`) |
| DOCX | python-docx with a raw-XML fallback |
| DOC | LibreOffice headless conversion (isolated profile, timeout) |
| EML / MSG | stdlib `email` (policy=default) / `extract-msg` (GPL-3.0: internal use only, ADR-015) |
| Encoding | Own fixed rule for TXT: UTF-8, Windows-1250, ISO-8859-2, fail instead of guessing (ADR-022) |
| Language detection | lingua-language-detector restricted to Polish and English |
| Auth | Server-side sessions in a cookie (not JWT), argon2id for local passwords, `ldap3` for AD |
| Proxy / TLS | Caddy |
| CSS | Plain CSS or a small framework served locally (no CDN calls at runtime) |
| Quality | ruff, mypy, pytest, pytest-cov, pre-commit, import-linter (module boundaries) |
| CI/CD | GitHub Actions → images in GHCR (`app`, `worker`, `db`, `proxy`; ADR-017) |

## 4. Repository layout

```
baza-wiedzy/
├── CLAUDE.md
├── README.md                  # short, points to docs/
├── Makefile
├── pyproject.toml
├── docker-compose.yml         # production
├── docker-compose.dev.yml     # dev overrides (mounts, reload)
├── docker-compose.test.yml    # make test-db: throwaway DB (tmpfs) + one-off test runner, no host ports
├── .env.example               # every variable documented
├── alembic.ini
├── alembic/                   # migrations
├── docker/
│   ├── app/Dockerfile
│   ├── worker/Dockerfile      # worker and ocr-worker: + tesseract pol/eng, ocrmypdf, libreoffice; target `test` (never released, ADR-023)
│   ├── db/                    # Dockerfile, dictionary/ (Hunspell pl + licence, polish.stop), initdb/ (app role only), spike.sql
│   └── caddy/                 # Dockerfile (non-root) + Caddyfile
├── src/baza_wiedzy/
│   ├── main.py  cli.py
│   ├── core/              # always enabled (section 6a)
│   │   ├── config.py  registry.py  events.py  module.py   # settings, module registry, event bus, core manifest
│   │   ├── db/            # models, session
│   │   ├── auth/          # providers (local, ldap), sessions, csrf
│   │   ├── permissions/   # permission checks (the catalog is assembled from manifests)
│   │   ├── audit/
│   │   ├── admin/         # admin panel skeleton
│   │   └── web/           # base templates, static/, locale/ (gettext)
│   └── modules/
│       ├── documents/     # module.py, routes, models, visibility.py, lifecycle.py, versions.py (new versions, title/description, history), download.py, batches.py (multi-upload results), categories.py + admin_routes.py (flat categories, ADR-037), deletion.py (hard deletion, file tombstones), duplicates.py (duplicate report, ADR-038), previews.py (page preview state, ADR-039), services/api.py, storage
│       ├── ingestion/     # module.py, extractors/, pipeline.py, sandbox.py, outbox.py, language.py, tasks.py (queues ingestion, ocr, preview), ocr.py, preview.py + preview_child.py (page previews of PDFs, ADR-039), services/api.py
│       └── search/        # module.py, models.py, backend.py (SearchBackend), postgres.py (queries, ranking), identifiers.py, indexer.py, tasks.py (search.refresh_document), snippets.py, routes, services/api.py
├── tests/             # unit/, integration/, search_golden/, ops/ (scripts without a stack (test_restore_cli.py with a stand-in for docker), fake_tar/ for the smoke test, restore_check.py for make restore-test and make update-test), fixtures/ (synthetic generators: samples.py, ole2.py, msg.py; search_corpus.py: golden corpus + make probki)
├── scripts/           # check_docs.py, check_release.py, smoke_test.sh, offline_bundle.sh, make_samples.py, test_clean.sh (make test-clean), backup.sh (ADR-041), restore.sh + restore_test.sh (ADR-042), perf_backup.sh, update.sh + rollback.sh + update_test.sh (ADR-043), lib/ops.sh (shared lock), install_schedule.sh + systemd/ (timers, logrotate, cron example), storage_cleanup.sh, monitor.sh, restore_drill.sh (ADR-044)
├── docs/
│   ├── en/
│   └── pl/
└── .github/           # workflows/ci.yml, workflows/release.yml, workflows/restore-test.yml, dependabot.yml
```

## 5. Commands (keep the Makefile as the single entry point)

`make up` · `make down` · `make logs` · `make test` · `make test-clean` · `make test-db` · `make smoke` · `make lint` (incl. `make lint-workflows`, `make lint-shell`) · `make fmt` · `make migrate` · `make revision branch=<branch> m="message"` · `make shell` · `make seed-samples` · `make probki DIR=<dir>` · `make perf N=<docs>` (manual) · `make perf-ocr PAGES=<n> [BEST=1]` (manual) · `make perf-preview DOCS=<n>` (manual) · `make perf-backup N=<docs>` (manual) · `make perf-update N=<docs>` (manual) · `make restore-test` · `make update-test` · `make relevance DIR=<docs> QUERIES=<file> AS=<user> [OCR=1]` (local only; company files never inside the public repository) · `make docs-check` · `make messages` · `make build`

If you add or rename a command, update this section and `docs/*/deployment-operations.md`.

## 6. Architecture rules

- Layers: routes (thin) → services (business logic) → db. Permission checks live in services/dependencies, never only in templates.
- Document visibility is enforced **in the SQL of every query** (search, lists, downloads), not by filtering results afterwards.
- Ingestion is asynchronous, idempotent and retryable. State lives in `document_versions.processing_status`. The upload request returns immediately.
- Module boundaries are rules, not suggestions: see section 6a.
- All search code lives in `src/baza_wiedzy/modules/search/` behind a `SearchBackend` interface, so the engine can be replaced (fallback: Meilisearch) without touching the rest.
- Configuration only through environment variables (pydantic-settings). Secrets through env or Docker secrets, never in the repo.
- Database stores UTC; the UI shows Europe/Warsaw.
- Migrations are forward-only and follow expand/contract so that version N−1 of the app still runs on the schema of version N (`rollback.sh` relies on it). A migration that breaks N−1 (contract) sets `contract = True` at module level and is announced in the changelog; `rollback.sh` then refuses (ADR-043). Never edit a migration that has been released.
- Original uploaded files are immutable. Derived files (OCR'd PDF, previews) are stored separately.

## 6a. Modular monolith

One codebase, one container image per role (`app`, `worker`), modules selected at start. Decisions: ADR-013, ADR-014 in `docs/en/decisions.md`.

- **Core** (always on): config, db, auth, permissions, audit, admin panel skeleton, module registry, event bus. **Modules**: `documents`, `ingestion`, `search` in `src/baza_wiedzy/modules/<name>/`. The core never imports a module.
- Enabled through `ENABLED_MODULES` (env). At startup the registry validates `requires` and fails with a readable error if a required module is missing. `ingestion` and `search` require `documents`; `search` also requires `ingestion`.
- **Manifest** (`module.py`, `manifest = ModuleManifest(...)`): name, version, requires, permissions, menu items, routers, templates, migrations branch and path, settings schema, background tasks, CLI commands, event subscriptions (`on_register`). Code references in a manifest are lazy strings (`package.module:attr`), so reading manifests imports nothing heavy.
- **Boundaries**: a module never imports the internals of another module. Allowed: `baza_wiedzy.core.*` and another module's `services/api.py` (only if declared in `requires`). Everything else goes through in-process events defined in `core/events.py`. Enforced by import-linter (`make lint`, CI). Do not weaken the contracts to make a change compile; change the design.
- **Events** are synchronous and in-process; the bus persists nothing. Payloads carry identifiers only. An event that must not be lost goes through the publisher's outbox table, written in the same transaction as the result and redelivered until it succeeds (`document.version.extracted` via `ing_outbox`, ADR-020), so handlers must be idempotent. Current events: `document.version.uploaded`, `document.version.extracted`, `document.published`, `document.metadata.changed`, `document.version.deleted` (the last three make `search` enqueue `search.refresh_document`; lost messages are found by the worker start, ADR-036, ADR-038). New events and their payloads are added to `core/events.py` and documented in the module docs.
- **Data ownership**: every module owns its tables, prefixed `doc_` (documents), `ing_` (ingestion), `srch_` (search); core tables have no prefix. No module reads or writes another module's tables directly; it calls that module's `services/api.py`. A foreign key may point to a table of a module that this module `requires`. `documents` owns document and version rows, categories and their assignments (ADR-037), processing status and e-mail metadata; `ingestion` owns the extracted text (`ing_parts`), its notes and outbox, and updates status and e-mail metadata through `documents.services.api`; `search` owns its index (`srch_parts`, `srch_documents`), copies the text through `ingestion.services.api` and the metadata through `documents.services.api` after `document.version.extracted` (ADR-020, ADR-026), indexes only the latest and the published version of each document (ADR-036), and gets visibility, the searched version and the filters (categories included; they are never copied into the index) from `documents.services.api.search_scope` in SQL.
- **Visibility rule**: `documents.services.api` provides the SQL fragment that implements document visibility (`visibility.py`: owner sees own documents in every state, drafts need `documents.read_drafts`, published `documents.read`, archived `documents.edit_any`); `search` injects it into its queries. Visibility stays in SQL.
- **Migrations**: one Alembic branch per module (`branch_labels`) plus a `core` branch; a branch that `requires` another has `depends_on` it. `baza-wiedzy migrate` upgrades **all** branches, independent of `ENABLED_MODULES` (the schema is always complete); `/ready` compares the database with all script heads.
- **Permissions**: the catalog is assembled from manifests. Codes are fixed in code; admins combine them into roles but never invent codes. A code may declare required codes (`Permission.requires`); the role editor refuses a role without them (ADR-025).
- **Extension points** (inside the repository only, no dynamic plugin loading): extractor registry (new format = new file in `ingestion/extractors/`), `SearchBackend`, login providers (local, LDAP), file storage (in `documents`).
- A new module needs: manifest, `services/api.py`, import-linter contract, docs `docs/en/modules/<name>.md` and `docs/pl/modules/<name>.md`, tests.
- Keep it thin. No dependency injection framework, no plugin system, no per-module deployments.

## 7. Search rules (critical)

- Every text part is indexed in three text-search configurations at once: `pl` (Hunspell + simple fallback), `english`, `simple_unaccent`. The detected language is informational and a filter, never a switch that decides which index is used.
- Queries are built with `websearch_to_tsquery` for each configuration and combined with OR. Quoted phrases and `-exclusion` must work; an exclusion removes the whole document (any part or the metadata), not only the matching part.
- Identifiers (codes, numbers, phone numbers, e-mail addresses, domains, IPv4) get normalised extra tokens without separators at indexing and the same joined alternatives in the query (`search/identifiers.py`, ADR-026). Numbers never match by trigram similarity. Changing these rules needs `baza-wiedzy reindex-search --all`.
- Ranking (ADR-027): title and e-mail subject (weight A) above file name and sender (B) above content; trigram near matches below exact matches; search phrases are never logged, audited or stored (ADR-025).
- Title, file name and e-mail headers are matched with tsvector **and** `pg_trgm`.
- Text is chunked (PDF per page, other text ≤ 100,000 characters per chunk) to stay under the 1 MB tsvector limit.
- `ts_headline` runs only on the visible page of results. Source text is not HTML-escaped by PostgreSQL: use sentinel markers for the highlight, escape in Python, then replace the sentinels with `<mark>`. Never mark raw snippets as safe.
- Changing a dictionary or configuration requires `baza-wiedzy reindex-search --all` (`search-check` compares the index with the extracted text). Document this whenever you touch search configuration.
- Keep the golden search tests in `tests/search_golden/` green (inflected forms, no-diacritics queries, English plurals, phrases, codes and numbers).

## 8. Security rules

- Validate uploads by content (own signature and structure checks, ADR-021), not only by extension. Enforce `MAX_UPLOAD_MB`. Store files under a generated UUID key, never under the user-supplied name. Beware path traversal in file names.
- Limit decompression and nesting: DOCX is a ZIP (zip-bomb limits), e-mail attachment depth ≤ 3, total extracted size limit, OCR and LibreOffice timeouts, isolated temp directories.
- Never render the HTML body of an e-mail as HTML. Convert to text.
- Every route requires `require_user` or `require_permission` (HTMX fragments included), except the public list in `tests/route_helpers.py` (`/health`, `/ready`, `/login`, `/static`, `GET /logout`, which only redirects to `/login`); that test fails for any new unprotected route, also in modules.
- CSRF protection on every state-changing request (HTMX included). Session cookie: HttpOnly, Secure, SameSite=Lax. Rate-limit login. Escape every LDAP filter value.
- Containers run as non-root. Postgres and Redis are not published on host ports. The worker and the ocr-worker need two database connections per process (job + event handler during outbox delivery; ADR-026). `worker`, `ocr-worker`, `db` and `redis` live only on the internal network `backend` (no internet); `app` is on `backend` and `default`; the proxy is the only entry point (ADR-024).
- Audit log every login, upload, publish/unpublish, archive/restore, download, delete, role/permission change, setting change, CLI password reset. Searches are never audited.
- Authors of other people's documents (list column, search results, author filter) only for `documents.services.api.can_see_authors` (ADR-030); for others the author is not read and an `author` parameter is ignored (no 403). Local passwords are reset with `baza-wiedzy users set-password` (local accounts only, never as an argument); no e-mail reset (ADR-029).
- Logs, audit and error messages never contain document content, file names, e-mail subjects or search phrases. Search phrases travel in URLs, so the proxy log drops query strings, `Referer`, `HX-Current-URL`, redirect targets, `Content-Disposition` and `X-CSRF-Token`, the app access log drops query strings, and database exceptions are logged without their message (ADR-025). `make smoke` checks it.
- Backups (ADR-041) are encrypted with age for two recipients on the way to the disk; `restore.sh` never overwrites a running installation (ADR-042) (never a plain dump or tar on disk); the age private keys and `.env` are never inside a backup or on the server's backup path; operations scripts print counts, sizes and random IDs only. Shell scripts pass `make lint-shell`, avoid `| grep -q` (pipefail), are idempotent, have documented exit codes and a `--dry-run` where they delete or overwrite.
- Test fixtures are synthetic. Never commit real company documents or real mail. The repository is public: real documents and queries are evaluated only locally with `make relevance` (inputs outside the repository, output never committed or pasted).

## 9. Documentation rules (MANDATORY)

The documentation is part of the product and you maintain it.

- Bilingual: for every topic there is `docs/en/<topic>.md` and `docs/pl/<topic>.md` with the same section structure (same headings, same order, translated). Update **both** in the same change. Each module has `docs/en/modules/<name>.md` and `docs/pl/modules/<name>.md`.
- Any change that affects behaviour, configuration, data model, permissions, search, deployment, operations or security must update the relevant docs in the same commit/PR.
- Every doc starts with the line `> Applies to: <version> · Last reviewed: <YYYY-MM-DD>` (Polish: `> Dotyczy: <wersja> · Ostatnia aktualizacja: <RRRR-MM-DD>`). Update it when you touch the file.
- Add an entry under `[Unreleased]` in `docs/en/changelog.md` and `docs/pl/changelog.md` for every user-visible or operator-visible change.
- Architectural or technology decisions go to `docs/en/decisions.md` / `docs/pl/decisions.md` as a new ADR entry. Do not rewrite old ADRs; supersede them.
- Tick the checklist in `docs/*/README.md` when a roadmap item is finished.
- `scripts/check_docs.py` (run by `make docs-check` and in CI) verifies: same file set in `en/` and `pl/`, same number of H2/H3 headings per file pair, the header line is present, `[Unreleased]` exists in both changelogs, every module in `src/baza_wiedzy/modules/` has `docs/en/modules/<name>.md` and `docs/pl/modules/<name>.md`, no owner placeholder and no wrong repository address (the repository is `https://github.com/rabbit099/KnowledgeCenter.git`; images are `ghcr.io/rabbit099/baza-wiedzy-*`). Keep it passing.
- Write for a future operator who has not seen the code: exact commands, expected output, what to do when it fails.

## 10. Testing rules

- New behaviour comes with tests. Bug fixes come with a regression test.
- Unit tests for extractors use small synthetic fixtures for each format, including: a text PDF, a scanned PDF, DOCX with a table, DOC, TXT in UTF-8 and Windows-1250, EML with a PDF attachment, MSG with an attachment.
- Integration tests run against real Postgres and Redis in Docker (no mocking the database).
- Tests depend only on tracked files: never on `.env`, `logs/`, `secrets/`, `backups/`, `perf-results/` or other local files, and they write only to temporary directories (guarded in `tests/ops/conftest.py`). A test that needs a tool (age, logrotate, systemd-analyze, Docker, Tesseract, LibreOffice) is skipped with a reason when it is missing, and does not compare a tool's output whitespace by whitespace (versions differ).
- Permission tests: a matrix of roles × actions, including "reader cannot see drafts" and "reader cannot find drafts through search".
- A performance test generates a synthetic corpus of 20,000 documents; search p95 target < 500 ms.

### Test data

Data in the repository is synthetic only. Phone numbers from the range 600 100 xxx, e-mail addresses and hosts in reserved domains (example.com, example.org), tax numbers (NIP) and contract numbers invented. No company names, numbers or fragments from real documents. Real documents and queries for the relevance check stay outside the repository (`make relevance DIR=… QUERIES=…` outside the repository tree).

## 11. Git workflow

- Feature branches, small commits, Conventional Commits (`feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`).
- Before every push: commit, then `make test-clean` (`make test` of the commit in a clean worktree, as in CI) besides `make lint` and `make docs-check`. A green `make test` in the working directory is not enough.
- `main` is protected; CI (lint, types, tests, docs-check, image build) must pass.
- Releases: SemVer tags `vX.Y.Z` trigger image builds to GHCR, published only after CI and the restore and update tests pass. The tag must equal `version` in `pyproject.toml` and both changelogs must have a `## [X.Y.Z]` section (`scripts/check_release.py`). The changelog `[Unreleased]` section becomes the new version. Workflow actions are pinned to commit SHAs; only the release publish job may write packages. Workflows are checked by `make lint` (actionlint, pinned image) and `tests/unit/test_github_config.py`: GitHub rejects a workflow with a YAML error as a whole and runs nothing, so quote step names containing `: ` or ` #`.

## 12. Definition of done

Code works and is typed; tests pass; `make lint` and `make docs-check` pass; docs (EN + PL) and changelog are updated; migrations are included; `.env.example` is updated when variables change; permissions and audit logging are covered for any new action.

## 13. Working style

- Before touching more than one file or making a design choice, state a short plan and wait for approval if the plan deviates from this file.
- Ask when a requirement is ambiguous. Do not silently expand scope.
- Prefer boring, well-known solutions. No new dependency without a reason written in the ADR log.
- Dependency cooldown (ADR-035): `exclude-newer` in `pyproject.toml` is the review date minus 14 days and moves only at the monthly dependency review; Docker tags and Dependabot updates are at least 14 days old (`cooldown: default-days: 14` in every `.github/dependabot.yml` entry, tested). Exceptions only for security fixes, through `exclude-newer-package`, documented (comment, ADR-015, changelog) and removed at the next review.
- At the end of each task report: what changed, how to test it manually, which docs were updated, open questions.

## 14. Open questions (mirror of `docs/en/decisions.md`)

1. Decided 2026-11-12: a Publisher publishes only their own documents; `documents.publish_any` is not part of the Publisher role.
2. Retention policy for archived documents and audit log (GDPR/RODO). Proposal: audit log 24 months, to be confirmed with the legal department / IOD.
3. TLS: working assumption internal CA (`TLS_MODE=files`), Let's Encrypt (`acme`) as a variant; to be confirmed with the domain administrator.
4. Backup destination and monitoring integration: `scripts/backup.sh` copies off the machine through the `BACKUP_REMOTE_CMD` hook (rsync over SSH recommended) and writes `status.json` for monitoring (ADR-041); the destination host is chosen by the operator; Zabbix items, thresholds and `scripts/monitor.sh` in ADR-044.
5. Decided 2026-11-12: Readers do not see archived documents.
6. Is a virus scan (ClamAV) required by company policy? Default: optional `antivirus` profile, off.
7. Decided 2026-12-07: about 40 users and about 100 documents at start, plus an import of older documents of unknown size; design target unchanged (20,000 documents, 100 users).
8. Decided 2026-11-17 (ADR-020): outbox table in `ingestion` for `document.version.extracted`, thin events, redelivery at worker start and by `baza-wiedzy events redeliver`; lost uploads are covered by `processing_status` (pending versions are enqueued at worker start).
