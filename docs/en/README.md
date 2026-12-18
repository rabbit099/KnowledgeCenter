# Baza Wiedzy — Documentation (English)

> Applies to: v0.7.0 · Last reviewed: 2026-12-18

Baza Wiedzy ("Knowledge Base", working name) is an internal web application. People upload documents (PDF, DOCX, DOC, TXT, EML, MSG); the system reads their text (OCR for scans) and finds documents containing a typed phrase. It runs in Docker on a Linux server.

Polish version of this documentation: [`../pl/`](../pl/README.md).

## Contents

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | Services, data flow, technology stack |
| [data-model.md](data-model.md) | Database tables, relations, indexes |
| [search.md](search.md) | How search works: Polish/English indexing, ranking, snippets |
| [user-guide.md](user-guide.md) | Search for users and administrators: syntax, inflection, numbers and codes, limits, visibility, privacy, operator commands |
| [ingestion-and-ocr.md](ingestion-and-ocr.md) | Upload pipeline, text extraction per format, OCR |
| [auth-and-permissions.md](auth-and-permissions.md) | Active Directory login, roles, permission catalog, audit |
| [installation.md](installation.md) | First installation on a server, step by step (runbook with a checklist) |
| [deployment-operations.md](deployment-operations.md) | Configuration, updates, rollback, backup, restore, schedule, monitoring (Zabbix), troubleshooting |
| [modules/documents.md](modules/documents.md), [modules/ingestion.md](modules/ingestion.md), [modules/search.md](modules/search.md) | Per module: scope, dependencies, permissions, tables, events, extension points |
| [decisions.md](decisions.md) | Decision log (ADR), assumptions and open questions |
| [changelog.md](changelog.md) | What changed in each version |

## Roadmap

Tick items when they are finished and documented.

### Phase 0 — Foundation
- [x] Repository, `pyproject.toml`, Makefile, pre-commit
- [x] Module registry: manifests, `ENABLED_MODULES`, event bus, boundary checks (import-linter)
- [x] Docker Compose: proxy, app, worker, db, redis (+ optional ClamAV profile)
- [x] Custom Postgres image with Polish Hunspell dictionary; spike result documented in `search.md`
- [x] Alembic baseline, `/health` and `/ready`
- [x] CI (lint, types, tests, docs-check, image build, smoke test); release workflow used for v0.1.0
- [x] `scripts/check_docs.py`

### Phase 1 — Users and permissions
- [x] Local break-glass admin (CLI), sessions, CSRF, login rate limit
- [x] Active Directory login, group → role mapping
- [x] Roles and permission catalog, admin UI for users and roles
- [x] Audit log and its viewer

### Phase 2 — Upload and ingestion
- [x] Upload with validation, storage, SHA-256, duplicate warning
- [x] Extractors: PDF (text), DOCX, DOC, TXT, EML, MSG (+ attachments)
- [x] Worker pipeline, statuses, retries, reprocess action
- [x] Language detection per part

### Phase 3 — Search
- [x] Publish, unpublish, archive, restore (moved from Phase 5; ADR-025), role rule "publish_any and edit_any require read_drafts"
- [x] Download of the original with safe headers, audited
- [x] No search phrases, file names or tokens in any log (proxy, app, database errors)
- [x] Synthetic Polish-English search corpus for golden tests and `make probki`
- [x] Indexing in `pl`, `english`, `simple_unaccent`, identifiers as extra tokens (ADR-026)
- [x] Search UI (plain GET form, no JavaScript needed), snippets, filters, sorting, pagination (ADR-027)
- [x] Metadata search with weights and `pg_trgm` near matches
- [x] Golden search tests on the synthetic corpus (in CI)
- [x] Performance test (20,000 and 100,000 documents, `make perf`, manual): p95 329 ms at 20,000 (ADR-028)
- [x] Local relevance check with own documents (`make relevance`, never in the repository)
- [x] Search guide for users and administrators (`user-guide.md`); author column and filter for editors (ADR-030); `users list` / `users set-password` (ADR-029)
- [x] Index the text parts of versions in "wymaga OCR" (`needs_ocr`) too: their text pages are already extracted
- [x] `search` reads parts through `ingestion.services.api` and declares `requires=("documents", "ingestion")` (ADR-020)
- [x] `search-check`, `reindex-search`, indexing of missing versions at worker start

### Phase 4 — OCR
- [x] Detection of pages without text (Phase 2: pages marked, version "wymaga OCR")
- [x] OCRmyPDF + Tesseract (`pol+eng`) in a child process for the marked pages, also in e-mail attachments; `ocr_applied` per part and version; no derived PDF, no Ghostscript (stage A, ADR-031)
- [x] After OCR, store the parts again and write `document.version.extracted` again in the same transaction (search replaces the rows of the version)
- [x] Upload of several files in one form, without JavaScript too; duplicates held for a decision (stage B, ADR-032)
- [x] Separate queue and service `ocr-worker`; automatic OCR up to `OCR_AUTO_MAX_PAGES`, "Uruchom OCR" / "Anuluj OCR", OCR states, `baza-wiedzy ocr --pending` (stage B, ADR-033)
- [x] Label "tekst z OCR" in search results and ranking × 0.9 for OCR text; measurements (`make perf-ocr`, fast vs `tessdata_best`, `--deskew`); golden search tests on defective scans; `make relevance` waits for OCR (stage C, ADR-034)

### Phase 5 — Document lifecycle
- [x] Versions, publishing a chosen version (draft / published / archived: Phase 3)
- [x] Categories, and the category filter in search
- [x] Preview in the browser: PDF pages as server-rendered images (stage D, ADR-039)
- [x] Editing the title or metadata reindexes `srch_documents` of the version (an event or a call through `search`)
- [x] Remove index rows of versions that are neither the latest nor the published one
- [x] Duplicate handling and permanent deletion of versions and documents (stage C, ADR-038)

### Phase 6 — Operations
- [x] Release workflow (tags → GHCR)
- [x] `update.sh`, `rollback.sh`
- [x] `backup.sh`, `restore.sh`, restore test procedure
- [x] `update.sh`, `backup.sh`, `restore.sh` cover `ocr-worker` (stopped during migrations and restore) and `/data/storage/.batches/` (in the files backup), as described in deployment-operations.md since 0.5.0
- [x] `update.sh` recreates `worker` (and `ocr-worker`) together with `app`, so that `/ready` does not report `no heartbeat for queue preview` (or `search`) after an update with a new worker command (0.6.0)
- [ ] Import of older documents: run with `PREVIEW_AUTO=false`, then fill in the previews with `baza-wiedzy previews --missing` (ADR-039)
- [x] Operator guide complete
- [ ] Backlog: a maintenance page from Caddy during the restart of an update (about 9 s; ADR-043)
- [ ] With release 0.8.0 (the first real migration after v0.6.0): `make update-test` covers the update 0.7.x → 0.8.0 with that migration (ADR-043)

### Phase 7 — Hardening and acceptance
- [ ] Security review against `CLAUDE.md` section 8
- [ ] Acceptance test with real documents (including scans and e-mails)
- [ ] User guide for readers and publishers
- [ ] On the server: the audit log and login limits see the real client addresses, not the Docker gateway (check in [auth-and-permissions.md](auth-and-permissions.md#authentication), client address)
- [ ] Separate database roles (schema owner for migrations vs application role without ownership rights) and `REVOKE UPDATE, DELETE, TRUNCATE` on `audit_log`
- [ ] Remove the `exclude-newer-package` exception for `opentelemetry-api` at the monthly dependency review once `exclude-newer` is past 2026-10-30 (ADR-015)
- [x] Remove the `exclude-newer-package` exception for `soupsieve` at the monthly dependency review in December 2026, once `exclude-newer` is past 2026-11-05 (ADR-015, Dependabot alert #2)
- [ ] On the server: the worker has no internet access (`make smoke` network check, or the command in deployment-operations.md, Security notes)
- [ ] Search relevance with the owner's real (non-confidential) documents and typical queries (locally, never committed)
- [ ] Search relevance in OCR text with the owner's own scans (`make relevance … OCR=1`, locally); decide again on `tessdata_best` and the rotation threshold if words are missed (ADR-034)
- [ ] On the server after the update to 0.5.0: `baza-wiedzy ocr --pending [--max-pages 30]` for scans from before 0.5.0; check OCR speed on the server CPU (`docker compose logs ocr-worker`, `seconds=` per document)
- [ ] Evaluate (backlog): typo correction in the text (vocabulary from `ts_stat` + trigrams); failed versions findable by title (a dictionary without diacritics was evaluated and rejected, ADR-028)
- [ ] Spike (backlog): PDF with a text layer without Ghostscript (a searchable PDF as a derived file, deferred in ADR-040; ADR-031 keeps text only; Ghostscript, AGPL, comes back only by the owner's decision)
- [ ] Search under concurrency: fewer relations per statement or PostgreSQL 18, if more than ~10 searches/s are needed (ADR-028); memory settings before 100,000 documents
- [ ] Backlog: a performance baseline on the target server (4 vCPU) during the pilot, before real documents are loaded; compare with the laptop figures only as a trend
- [ ] Delete or shorten old proxy logs from before 0.4.0 if they may contain CSRF tokens (changelog 0.4.0, Security)
