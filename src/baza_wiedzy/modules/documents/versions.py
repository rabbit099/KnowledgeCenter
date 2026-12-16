"""Versions of a document and its metadata (Phase 5 stage A, ADR-036).

New version ("Wgraj nową wersję"): the owner with documents.upload, or anyone with
documents.edit_any who can see the document; not for archived documents (restore first). The
document row is locked, so two simultaneous uploads get consecutive numbers. A file identical to
any version of the same document is refused ("identyczna z wersją N"); a file identical to
another visible document is held for "Wgraj mimo to" / "Pomiń" like a new document (ADR-032,
handled by the route). The new version becomes `latest_version_id`; a published document stays
published in its current version until someone publishes the new one (lifecycle.py,
"publish_version"). OCR still waiting for the version that stops being the latest (and is not
the published one) is stopped: nobody will search it.

History: the owner and holders of documents.read_drafts (publish_any and edit_any require it)
see every version and can download each one. Everyone else sees only the version shown to them
(`Document.current_version_id`: the published one), with its number and publication date.

Metadata: title and description, edited by the same people who may upload a new version. The
edit sets title_source "user" (an e-mail subject never replaces it again) and
metadata_changed_at, which tells search to re-read the metadata.

Audit (identifiers only, never a title, a file name or a note): document.upload with version_no
for a new version, document.metadata_change with the names of the changed fields.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from baza_wiedzy.core.audit.service import Actor, record
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.web.i18n import N_
from baza_wiedzy.modules.documents import previews, processing
from baza_wiedzy.modules.documents.filetypes import UnsupportedFile
from baza_wiedzy.modules.documents.models import (
    OCR_QUEUED,
    OCR_RUNNING,
    STATUS_ARCHIVED,
    Document,
    Version,
)
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.documents.upload import MAX_TITLE, Received, check
from baza_wiedzy.modules.documents.visibility import visibility_clause

log = logging.getLogger(__name__)

MAX_NOTE = 500
MAX_DESCRIPTION = 2000


class VersionError(Exception):
    """message: English gettext id shown to the user (never document data)."""

    status_code = 422

    def __init__(self, message: str, **values: object) -> None:
        super().__init__(message)
        self.message = message
        self.values = values


class NotVisible(VersionError):
    status_code = 404


class NotAllowed(VersionError):
    status_code = 403


def can_edit(user: CurrentUser, document: Document) -> bool:
    """New version, title and description: the owner with documents.upload, or
    documents.edit_any (for any document the user can see)."""
    if user.can("documents.edit_any"):
        return True
    return document.owner_id == user.id and user.can("documents.upload")


def can_see_history(user: CurrentUser, document: Document) -> bool:
    """Every version (list, download, extracted text): the owner and documents.read_drafts."""
    return document.owner_id == user.id or user.can("documents.read_drafts")


def shown_version_id(user: CurrentUser, document: Document) -> uuid.UUID | None:
    """The version the document page shows: the latest one to people who see the history (they
    work on it), the current one (published, else latest) to everyone else."""
    if can_see_history(user, document):
        return document.latest_version_id
    return document.current_version_id()


def version_allowed(user: CurrentUser, document: Document, version: Version) -> bool:
    """May this user see this version of a document they can see?"""
    return can_see_history(user, document) or version.id == document.current_version_id()


def locked_document(db: Session, user: CurrentUser, document_id: uuid.UUID) -> Document:
    document = db.scalar(
        select(Document)
        .where(Document.id == document_id, visibility_clause(user))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if document is None:
        raise NotVisible(N_("The document does not exist or you cannot see it."))
    return document


def check_new_version(db: Session, user: CurrentUser, document: Document, sha256: str) -> None:
    """Refuse before anything is stored: permission, archived document, identical content."""
    if not can_edit(user, document):
        raise NotAllowed(N_("You are not allowed to do this with this document."))
    if document.status == STATUS_ARCHIVED:
        raise VersionError(N_("An archived document gets no new versions. Restore it first."))
    same = db.scalar(
        select(Version.version_no)
        .where(Version.document_id == document.id, Version.sha256 == sha256)
        .order_by(Version.version_no)
        .limit(1)
    )
    if same is not None:
        raise VersionError(N_("The file is identical to version %(no)s of this document."), no=same)


@dataclass(frozen=True)
class NewVersion:
    document: Document
    version: Version
    stopped_ocr: uuid.UUID | None


def create_version(
    db: Session,
    storage: LocalStorage,
    received: Received,
    *,
    user: CurrentUser,
    document_id: uuid.UUID,
    raw_filename: str,
    note: str,
    ip: str | None,
    preview_auto: bool = False,
) -> NewVersion:
    """Store the file as the next version of a document (the caller commits)."""
    document = locked_document(db, user, document_id)
    try:
        check_new_version(db, user, document, received.sha256)
    except VersionError:
        received.path.unlink(missing_ok=True)
        raise
    filename, kind = check(received, raw_filename)
    highest = db.scalar(
        select(func.max(Version.version_no)).where(Version.document_id == document.id)
    )
    # Numbers of deleted versions are not given again (ADR-038).
    number = max(highest or 0, document.last_version_no or 0) + 1
    document.last_version_no = number
    key = storage.store(received.path)
    clean_note = " ".join(note.split())[:MAX_NOTE] or None
    version = Version(
        id=uuid.uuid4(),
        document_id=document.id,
        version_no=number,
        kind=kind,
        original_filename=filename,
        size_bytes=received.size,
        sha256=received.sha256,
        storage_key=key,
        uploaded_by=user.id,
        note=clean_note,
        preview_status=previews.initial_status(kind, preview_auto),
    )
    db.add(version)
    db.flush()
    previous = document.latest_version_id
    document.latest_version_id = version.id
    document.updated_at = datetime.now(UTC)
    stopped = None
    if previous is not None and previous != document.published_version_id:
        old = db.get(Version, previous)
        waiting = old is not None and old.ocr_status in (OCR_QUEUED, OCR_RUNNING)
        if waiting and processing.cancel_ocr(db, previous):
            stopped = previous
    record(
        db,
        "document.upload",
        Actor(user.id, user.username),
        entity_type="document",
        entity_id=document.id,
        ip=ip,
        details={
            "version_id": str(version.id),
            "version_no": number,
            "sha256": received.sha256,
            "size_bytes": received.size,
            "kind": kind,
        },
    )
    log.info(
        "document version uploaded: document=%s version=%s version_no=%s kind=%s",
        document.id,
        version.id,
        number,
        kind,
    )
    return NewVersion(document=document, version=version, stopped_ocr=stopped)


def edit_metadata(
    db: Session,
    user: CurrentUser,
    document_id: uuid.UUID,
    *,
    title: str,
    description: str,
    ip: str | None,
) -> list[str]:
    """Change the title and the description; returns the names of the changed fields (empty:
    nothing changed, nothing audited). The caller commits."""
    document = locked_document(db, user, document_id)
    if not can_edit(user, document):
        raise NotAllowed(N_("You are not allowed to do this with this document."))
    clean_title = " ".join(title.split())
    if not clean_title:
        raise VersionError(N_("The title must not be empty."))
    if len(clean_title) > MAX_TITLE:
        raise VersionError(N_("The title is too long (at most %(n)s characters)."), n=MAX_TITLE)
    clean_description = description.strip().replace("\r\n", "\n") or None
    if clean_description and len(clean_description) > MAX_DESCRIPTION:
        raise VersionError(
            N_("The description is too long (at most %(n)s characters)."), n=MAX_DESCRIPTION
        )
    changed = []
    if clean_title != document.title:
        changed.append("title")
    if clean_description != document.description:
        changed.append("description")
    if not changed:
        return []
    now = datetime.now(UTC)
    document.title = clean_title
    document.title_source = "user"
    document.description = clean_description
    document.metadata_changed_at = now
    document.updated_at = now
    record(
        db,
        "document.metadata_change",
        Actor(user.id, user.username),
        entity_type="document",
        entity_id=document.id,
        ip=ip,
        details={"fields": changed},
    )
    log.info("document metadata changed: document=%s fields=%s", document.id, ",".join(changed))
    return changed


def get_version(
    db: Session, user: CurrentUser, document_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[Document, Version] | None:
    """A version of a visible document, only if this user may see that version."""
    row = db.execute(
        select(Document, Version)
        .join(Version, Version.document_id == Document.id)
        .where(Document.id == document_id, Version.id == version_id, visibility_clause(user))
    ).first()
    if row is None or not version_allowed(user, row[0], row[1]):
        return None
    return row[0], row[1]


__all__ = [
    "MAX_DESCRIPTION",
    "MAX_NOTE",
    "NewVersion",
    "NotAllowed",
    "NotVisible",
    "UnsupportedFile",
    "VersionError",
    "can_edit",
    "can_see_history",
    "check_new_version",
    "create_version",
    "edit_metadata",
    "get_version",
    "shown_version_id",
    "version_allowed",
]
