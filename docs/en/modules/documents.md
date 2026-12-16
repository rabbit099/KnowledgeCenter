# Module: documents

> Applies to: v0.6.0 · Last reviewed: 2026-12-16

## Scope

Owns documents, their versions, categories and the lifecycle (draft → published → archived), the storage of original and derived files, downloads and the document visibility rule. Upload validation belongs here; text extraction does not (see [ingestion](ingestion.md)).

## Dependencies

Requires no other module. Required by [ingestion](ingestion.md) and [search](search.md).

## Permissions

`documents.read`, `documents.upload`, `documents.publish`, `documents.publish_any`, `documents.read_drafts`, `documents.edit_any`, `documents.delete`, `categories.manage`. Meaning of each code: [auth-and-permissions.md](../auth-and-permissions.md).

## Tables

`doc_categories`, `doc_document_categories`, `doc_documents`, `doc_versions` (including `processing_status` and processing metadata), `doc_email_metadata`. See [data-model.md](../data-model.md).

## Events

- Publishes `document.version.uploaded` (`document_id`, `version_id`) after a new version is stored.
- Publishes `document.published` (`document_id`, `version_id`) after a document or a chosen version is published (Phase 3; Phase 5 also for `publish_version`, after the commit). Search subscribes to re-index the document (ADR-036); visibility itself is still read live, so unpublishing, archiving and restoring need no reindex.
- Publishes `document.metadata.changed` (`document_id`) after a title or description edit (Phase 5, after the commit). Search subscribes.
- Publishes `document.version.deleted` (`document_id`, `version_id`) after a version was deleted permanently (Phase 5 stage C, after the commit; the rows of the version are already gone). Search subscribes to re-index the remaining versions. Deleting a whole document publishes nothing (its index rows go with the cascade).
- Subscribes to nothing.

## Public interface

`modules/documents/services/api.py`, the only part other modules may import. Implemented (Phase 2, stage A; Phase 3): `visibility_clause(user)` (the SQL condition for every query, `visibility.py`: own documents in every state for the owner, drafts for `documents.read_drafts`, published for `documents.read`, archived for `documents.edit_any`), `can_see_authors(user)` (who sees authors of other people's documents, ADR-030), `list_documents(..., owner_id=)` (author filter for them), `Document.current_version_id()` (published version of published and archived documents, latest of drafts), the status constants `STATUS_DRAFT`, `STATUS_PUBLISHED`, `STATUS_ARCHIVED`, `get_visible_document`, `versions_of`, `list_documents`, `visible_duplicates` (only documents the user may see). For `ingestion` (stage B): `claim`, `finish`, `fail`, `retry_later`, `reset_for_reprocess`, `recover_stuck`, `ids_with_status` (processing status, each transition under a row lock and only for the attempt that claimed the version, see `processing.py`), `save_email_metadata`, `apply_subject_title` (e-mail subject as the default title), `email_metadata_of`, `get_visible_version`, `can_reprocess(user, document)`, `original_path(storage_dir, key)`, and the upload checks `sanitize_filename` and `detect_kind` (also used for e-mail attachments). No derived files: OCR keeps only text (ADR-031).

Phase 4 stage B: the OCR state of a version (`doc_versions.ocr_status`, `documents_0005`) and its transitions `request_ocr`, `claim_ocr` (fewest scanned pages first, `SKIP LOCKED`), `finish_ocr`, `fail_ocr`, `cancel_ocr`, `ocr_still_running`, `recover_ocr`, `ocr_candidates`, `set_ocr_pages`; `finish` takes the decision of the text pass (`ocr_status`, `ocr_pages`). `ocr_override` (`documents_0006`): set by `request_ocr(..., override=True)` (`baza-wiedzy ocr <ID> --ignore-page-limit`), cleared when the attempt ends. Upload of several files: `batches.py` (ADR-032; JSON in `/data/storage/.batches/`, removed after `UPLOAD_BATCH_HOURS` by the next upload and `storage-cleanup`); a possible duplicate waits for "Wgraj mimo to" / "Pomiń".

Phase 5 stage A (ADR-036): `versions.py` (new versions, title and description, who sees the history), `can_edit(user, document)` (new version, title, description; also behind `can_reprocess`), `get_visible_version` also refuses versions outside the history for readers (only the published one), `indexable_version_ids()` (SQL: the latest and the published version of every document, evaluated in the statement that uses it), `indexable_versions(db)` (with `metadata_changed_at`, for `search-check`), `indexable_versions_of(db, document_id)`, and `IndexMetadata.indexable`. `ocr_candidates` returns only indexable versions.

## Extension points

File storage: originals and derived files are accessed through a storage interface (local disk first), so another backend can be added without touching the callers.

## Status

Phase 2, stage A: tables `doc_documents`, `doc_versions`, `doc_email_metadata` (`documents_0002`); storage on the `storage` volume; upload with type detection by content (ADR-021), size limit, sanitised file names and SHA-256; drafts with visibility in SQL; pages "Moje dokumenty" (`/documents`, permission `documents.upload` or `documents.read_drafts`), "Wgraj dokument" and the document page; duplicate warning; audit `document.upload`; command `baza-wiedzy storage-cleanup`. Stage B: processing status transitions and e-mail metadata for `ingestion`; the document page loads the extracted parts from `ingestion` when that module is enabled. Phase 3, stage A (ADR-025): lifecycle actions on the document page — Publikuj, Cofnij publikację, Archiwizuj, Przywróć (`lifecycle.py`, `POST /documents/<id>/lifecycle`, audited `document.publish|unpublish|archive|restore`), columns `published_at`, `published_by`, `archived_at` and the check "published needs a published version" (`documents_0004`), the owner sees own documents in every state, a status column in "Moje dokumenty", a warning when the content is not (fully) searchable; download of the original (`download.py`, `GET /documents/<id>/download`, audited `document.download`); `documents.publish_any` and `documents.edit_any` require `documents.read_drafts` in a role. User versions, categories, duplicate handling and preview come in Phase 5.

Phase 5 stage A (ADR-036): "Wgraj nową wersję" (`POST /documents/<id>/versions`, one file and an optional note, `documents_0007`), the version history with "Pobierz" (`GET /documents/<id>/versions/<vid>/download`) and "Opublikuj tę wersję" (lifecycle action `publish_version`, or `publish` with a chosen version for a draft), restoring an older version by publishing it again, title and description (`POST /documents/<id>/metadata`), readers see the number and publication date of the published version, the marker "nowsza wersja czeka na publikację" in "Moje dokumenty". Categories, duplicate handling, hard delete and preview: next stages of Phase 5.

Phase 5 stage D (ADR-039): page previews of PDF versions (`previews.py`, `documents_0010`): the preview page `GET /documents/<id>/versions/<vid>/preview` (audited `document.preview` once per opening) and the page images `…/preview/<n>` (WebP, the download rule, private headers), the state of a version (`preview_status`, "pending" at upload when `PREVIEW_AUTO`), files in `derived/` (`LocalStorage.derived_dir`, `install_preview`; removed with the original). Public interface: `previews` (`claim`, `fail`, `request`, `missing`, `pending`) and `finish_preview` (installs the pages under the lock of the version) for the renderer in `ingestion`.

Phase 5 stage C (ADR-038): permanent deletion (`deletion.py`, `documents_0009`): `GET|POST /documents/<id>/delete` and `GET|POST /documents/<id>/versions/<vid>/delete` (`documents.delete`; confirmation by version number or the beginning of the ID, reason `duplicate` or `erasure`, works without JavaScript), files removed after the commit with tombstones in `doc_file_deletions` and retried by `storage-cleanup`, which also removes unreferenced originals (with a brake); `last_version_no` keeps numbers from being given again. Duplicate report (`duplicates.py`, `/admin/duplicates`, `documents.edit_any`; admin menu item "Duplicates"): groups by the SHA-256 of the latest version inside the viewer's visibility, "keep the chosen one, archive the others" through the lifecycle. Public interface: `version_exists` (a worker drops the result of a deleted version). Audit `document.delete`, `document.version_delete`.

Phase 5 stage B (ADR-037): flat categories (`categories.py`, `documents_0008`): the admin page "Kategorie" (`admin_routes.py`, `/admin/categories`, `categories.manage`; admin menu item from the manifest), assigning on the document page in the metadata form (`can_edit`), labels on the document page, the command `baza-wiedzy categories list | assign`. Public interface: `all_categories`, `categories_of(document ids)` (the caller has checked visibility), `category_links()` (SQL for the search facet), `sorted_categories`, `NO_CATEGORY`; `ScopeFilters.categories` / `uncategorised` filter `search_scope` with `EXISTS`. Audit `category.create|rename|delete`, `document.categories_change`.
