"""Public interface of the documents module (the only part other modules may import).

Visibility (CLAUDE.md 6, ADR-013, ADR-025): every query that returns documents or versions
applies `visibility_clause(user)` in SQL, never a filter on results (rules in visibility.py:
the owner sees own documents in every state; drafts: documents.read_drafts; published:
documents.read; archived: documents.edit_any).
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import func, null, or_, select
from sqlalchemy.orm import Session

from baza_wiedzy.core.db.models import User
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.web.pagination import Page
from baza_wiedzy.modules.documents import previews
from baza_wiedzy.modules.documents.categories import NONE as NO_CATEGORY
from baza_wiedzy.modules.documents.categories import (
    all_categories,
    categories_of,
    category_links,
    sorted_categories,
)
from baza_wiedzy.modules.documents.filenames import sanitize as sanitize_filename
from baza_wiedzy.modules.documents.filetypes import UnsupportedFile
from baza_wiedzy.modules.documents.filetypes import detect as detect_kind
from baza_wiedzy.modules.documents.models import (
    DONE,
    FAILED,
    NEEDS_OCR,
    OCR_DONE,
    OCR_FAILED,
    OCR_NONE,
    OCR_ON_HOLD,
    OCR_QUEUED,
    OCR_RUNNING,
    OCR_SKIPPED,
    PENDING,
    PROCESSING,
    STATUS_ARCHIVED,
    STATUS_DRAFT,
    STATUS_PUBLISHED,
    Category,
    Document,
    EmailMetadata,
    Version,
)
from baza_wiedzy.modules.documents.processing import (
    Claim,
    OcrClaim,
    ProcessingBusy,
    apply_subject_title,
    cancel_ocr,
    claim,
    claim_ocr,
    fail,
    fail_ocr,
    finish,
    finish_ocr,
    ids_with_status,
    ocr_candidates,
    ocr_still_running,
    recover_ocr,
    recover_stuck,
    request_ocr,
    reset_for_reprocess,
    retry_later,
    save_email_metadata,
    set_ocr_pages,
    version_exists,
)
from baza_wiedzy.modules.documents.scope import (
    KIND_GROUPS,
    IndexMetadata,
    ScopeFilters,
    index_metadata,
    indexable_version_ids,
    indexable_versions,
    indexable_versions_of,
    search_scope,
    visible_owners,
)
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.documents.versions import can_edit, version_allowed
from baza_wiedzy.modules.documents.visibility import visibility_clause

__all__ = [
    "AUTHOR_PERMISSIONS",
    "DONE",
    "FAILED",
    "KIND_GROUPS",
    "NEEDS_OCR",
    "NO_CATEGORY",
    "OCR_DONE",
    "OCR_FAILED",
    "OCR_NONE",
    "OCR_ON_HOLD",
    "OCR_QUEUED",
    "OCR_RUNNING",
    "OCR_SKIPPED",
    "PENDING",
    "PROCESSING",
    "STATUS_ARCHIVED",
    "STATUS_DRAFT",
    "STATUS_PUBLISHED",
    "Category",
    "Claim",
    "Document",
    "EmailMetadata",
    "IndexMetadata",
    "OcrClaim",
    "ProcessingBusy",
    "ScopeFilters",
    "UnsupportedFile",
    "Version",
    "all_categories",
    "apply_subject_title",
    "can_edit",
    "can_reprocess",
    "can_see_authors",
    "cancel_ocr",
    "categories_of",
    "category_links",
    "claim",
    "claim_ocr",
    "detect_kind",
    "email_metadata_of",
    "fail",
    "fail_ocr",
    "finish",
    "finish_ocr",
    "finish_preview",
    "forget_lost_previews",
    "get_visible_document",
    "get_visible_version",
    "ids_with_status",
    "index_metadata",
    "indexable_version_ids",
    "indexable_versions",
    "indexable_versions_of",
    "list_documents",
    "ocr_candidates",
    "ocr_still_running",
    "original_path",
    "previews",
    "recover_ocr",
    "recover_stuck",
    "request_ocr",
    "reset_for_reprocess",
    "retry_later",
    "sanitize_filename",
    "save_email_metadata",
    "search_scope",
    "set_ocr_pages",
    "sorted_categories",
    "version_exists",
    "versions_of",
    "visibility_clause",
    "visible_duplicates",
    "visible_owners",
]


def get_visible_document(db: Session, user: CurrentUser, document_id: uuid.UUID) -> Document | None:
    return db.scalar(select(Document).where(Document.id == document_id, visibility_clause(user)))


def versions_of(db: Session, document: Document) -> list[Version]:
    return list(
        db.scalars(
            select(Version)
            .where(Version.document_id == document.id)
            .order_by(Version.version_no.desc())
        )
    )


AUTHOR_PERMISSIONS = ("documents.read_drafts", "documents.publish_any", "documents.edit_any")


def can_see_authors(user: CurrentUser) -> bool:
    """Who sees the author of other people's documents (list column, search results, author
    filter): the roles that work with other people's documents. publish_any and edit_any
    require read_drafts (ADR-025), so in practice: holders of documents.read_drafts, and Admin.
    Everyone else never gets author names, and an author parameter is ignored (ADR-030)."""
    return any(user.can(code) for code in AUTHOR_PERMISSIONS)


def list_documents(
    db: Session,
    user: CurrentUser,
    *,
    q: str = "",
    scope: str = "own",
    page: int = 1,
    owner_id: uuid.UUID | None = None,
) -> Page[Any]:
    """Rows of (Document, latest Version, author name or None). scope: own (default) or all
    (every visible one). Author names and the owner filter only for can_see_authors(user)."""
    show_authors = can_see_authors(user)
    author = func.coalesce(User.display_name, User.username) if show_authors else null()
    query = (
        select(Document, Version, author.label("author"))
        .join(Version, Version.id == Document.latest_version_id)
        .where(visibility_clause(user))
        .order_by(Document.created_at.desc(), Document.id)
    )
    if show_authors:
        query = query.join(User, User.id == Document.owner_id)
        if owner_id is not None:
            query = query.where(Document.owner_id == owner_id)
            scope = "all"
    if scope != "all":
        query = query.where(Document.owner_id == user.id)
    if q:
        like = f"%{q.lower()}%"
        query = query.where(
            or_(
                func.lower(Document.title).like(like),
                func.lower(Version.original_filename).like(like),
            )
        )
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    size = 25
    page = max(1, min(page, max(1, -(-total // size))))
    rows = [tuple(row) for row in db.execute(query.limit(size).offset((page - 1) * size))]
    return Page(items=rows, page=page, total=total, size=size)


def visible_duplicates(
    db: Session, user: CurrentUser, sha256: str, *, exclude_version_id: uuid.UUID | None = None
) -> list[Document]:
    """Other documents with a version of identical content that THIS user may see.

    Never looks at documents the user cannot see (for example other people's drafts), so the
    duplicate warning does not reveal their existence.
    """
    query = (
        select(Document)
        .join(Version, Version.document_id == Document.id)
        .where(Version.sha256 == sha256, visibility_clause(user))
        .distinct()
        .order_by(Document.title)
        .limit(10)
    )
    if exclude_version_id is not None:
        query = query.where(Version.id != exclude_version_id)
    return list(db.scalars(query))


def get_visible_version(
    db: Session, user: CurrentUser, version_id: uuid.UUID
) -> tuple[Document, Version] | None:
    """A version together with its document, only if the user may see the document and that
    version (Phase 5: readers see only the published version, not the history)."""
    row = db.execute(
        select(Document, Version)
        .join(Version, Version.document_id == Document.id)
        .where(Version.id == version_id, visibility_clause(user))
    ).first()
    if row is None or not version_allowed(user, row[0], row[1]):
        return None
    return row[0], row[1]


def can_reprocess(user: CurrentUser, document: Document) -> bool:
    """Owner with documents.upload for own documents; documents.edit_any for any document."""
    return can_edit(user, document)


def email_metadata_of(db: Session, version_id: uuid.UUID) -> EmailMetadata | None:
    return db.get(EmailMetadata, version_id)


def forget_lost_previews(db: Session, storage_dir: str | Path) -> int:
    """Reset "ready" previews whose page files are missing (after a restore; ADR-041)."""
    return previews.forget_lost(db, LocalStorage(storage_dir))


def finish_preview(
    db: Session,
    storage_dir: str | Path,
    version_id: uuid.UUID,
    rendered: Path,
    *,
    pages: int,
    truncated: bool,
) -> bool:
    """Install rendered preview pages under the lock of the version (ADR-039); False when the
    version is gone or no longer pending (the caller removes `rendered`)."""
    return previews.finish(
        db, LocalStorage(storage_dir), version_id, rendered, pages=pages, truncated=truncated
    )


def original_path(storage_dir: str | Path, storage_key: str) -> Path:
    """Read-only path of the original file of a version (the key is validated as a UUID)."""
    return LocalStorage(storage_dir).original_path(storage_key)
