"""Page previews of PDF versions: state in doc_versions, files in storage (Phase 5 stage D,
ADR-039).

The worker (ingestion module, queue "preview") renders the pages in a child process into a
temporary directory on the storage volume and calls `finish`, which moves the directory into
place and marks the version "ready" in one locked step. A version deleted meanwhile has no row
to lock: the rendered pages are dropped and nothing is left behind. A deletion that starts
after `finish` took the lock waits for it and then removes the preview with the original
(doc_file_deletions, storage-cleanup). Two attempts for the same version (an automatic one and
`previews --missing`) are harmless: the second finds "ready" and drops its pages.

States (preview_status): NULL none asked for (not a PDF, or PREVIEW_AUTO was off), "pending"
(queued or rendering), "ready", "failed" (damaged file or a limit; message in preview_error),
"skipped" (password protected). Only PDF versions get previews; other formats are downloaded.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.orm import Session

from baza_wiedzy.modules.documents.models import Version
from baza_wiedzy.modules.documents.storage import LocalStorage

PENDING, READY, FAILED, SKIPPED = "pending", "ready", "failed", "skipped"
KIND = "pdf"


def initial_status(kind: str, auto: bool) -> str | None:
    """preview_status of a new version: "pending" for a PDF when PREVIEW_AUTO is on."""
    return PENDING if auto and kind == KIND else None


@dataclass(frozen=True)
class PreviewJob:
    version_id: uuid.UUID
    storage_key: str


def claim(db: Session, version_id: uuid.UUID) -> PreviewJob | None:
    """The version to render, or None (deleted, not a PDF, or not pending any more)."""
    version = db.get(Version, version_id)
    if version is None or version.kind != KIND or version.preview_status != PENDING:
        return None
    return PreviewJob(version.id, version.storage_key)


def _locked(db: Session, version_id: uuid.UUID) -> Version | None:
    return db.scalar(
        select(Version)
        .where(Version.id == version_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def finish(
    db: Session,
    storage: LocalStorage,
    version_id: uuid.UUID,
    rendered: Path,
    *,
    pages: int,
    truncated: bool,
) -> bool:
    """Install the rendered pages and mark the version ready (the caller commits at once).
    False: the version is gone or no longer pending; the caller removes `rendered`."""
    version = _locked(db, version_id)
    if version is None or version.preview_status != PENDING:
        return False
    storage.install_preview(version.storage_key, rendered)
    version.preview_status = READY
    version.preview_pages = pages
    version.preview_truncated = truncated
    version.preview_error = None
    return True


def fail(db: Session, version_id: uuid.UUID, *, status: str, message: str) -> bool:
    """failed or skipped with a readable message. False: the version is gone or not pending."""
    assert status in (FAILED, SKIPPED)
    version = _locked(db, version_id)
    if version is None or version.preview_status != PENDING:
        return False
    version.preview_status = status
    version.preview_error = message
    version.preview_pages = None
    version.preview_truncated = None
    return True


def request(
    db: Session, version_ids: list[uuid.UUID], *, failed_too: bool = False
) -> list[uuid.UUID]:
    """Mark PDF versions "pending" (CLI previews): those without a preview, with failed_too also
    failed and skipped ones. Returns the versions to enqueue."""
    condition: ColumnElement[bool] = Version.preview_status.is_(None)
    if failed_too:
        condition = or_(condition, Version.preview_status.in_((FAILED, SKIPPED)))
    rows = db.scalars(
        update(Version)
        .where(Version.id.in_(version_ids), Version.kind == KIND, condition)
        .values(
            preview_status=PENDING, preview_error=None, preview_pages=None, preview_truncated=None
        )
        .returning(Version.id)
    )
    return list(rows)


def forget_lost(db: Session, storage: LocalStorage) -> int:
    """Versions marked "ready" whose page files are gone get no preview state again (NULL), so
    `missing` finds them. Happens after a restore: backups leave derived/ out (ADR-041), the
    database still says "ready". Returns how many were reset."""
    lost = [
        version_id
        for version_id, key in db.execute(
            select(Version.id, Version.storage_key).where(Version.preview_status == READY)
        )
        if not storage.preview_page(key, 1).is_file()
    ]
    for start in range(0, len(lost), 500):
        db.execute(
            update(Version)
            .where(Version.id.in_(lost[start : start + 500]), Version.preview_status == READY)
            .values(preview_status=None, preview_pages=None, preview_truncated=None)
        )
    return len(lost)


def missing(db: Session, *, failed_too: bool = False, limit: int = 100_000) -> list[uuid.UUID]:
    """PDF versions worth a preview that have none: the latest and the published version of
    each document (like OCR, older versions are rarely opened; `previews ID` renders any)."""
    from baza_wiedzy.modules.documents.scope import indexable_version_ids

    states: ColumnElement[bool] = Version.preview_status.is_(None)
    if failed_too:
        states = or_(states, Version.preview_status.in_((FAILED, SKIPPED)))
    return list(
        db.scalars(
            select(Version.id)
            .where(Version.kind == KIND, states, Version.id.in_(indexable_version_ids()))
            .order_by(Version.uploaded_at)
            .limit(limit)
        )
    )


def pending(db: Session) -> list[uuid.UUID]:
    """Versions waiting for a preview (worker start: messages lost while Redis was down)."""
    return list(db.scalars(select(Version.id).where(Version.preview_status == PENDING)))
