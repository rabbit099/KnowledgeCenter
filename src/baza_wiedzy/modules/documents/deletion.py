"""Hard deletion of versions and documents (Phase 5 stage C, ADR-038), permission
documents.delete (Admin by default).

What goes: the version rows and, through foreign keys with ON DELETE CASCADE declared by their
owners, everything that refers to them (extracted text and notes in ingestion, index rows in
search, e-mail headers, category assignments of a deleted document). Queued work needs no
removal from Redis: every job finds its version through the database (ingestion claims the
version under a row lock, OCR claims "the next queued version", search re-reads the document)
and does nothing once the row is gone. Files: the storage key is written to doc_file_deletions
in the same transaction; `purge` removes the files after the commit and then the row. A file
that cannot be removed keeps its row and is retried by `baza-wiedzy storage-cleanup`, which
also removes originals no version refers to (a crash between storing and committing).

Rules (the document row is locked, so a publication or a new version waits for the deletion
and then sees its result):
- the only version of a document cannot be deleted: delete the document instead;
- the published version of a published document only together with another version to
  publish instead (or after "Cofnij publikację");
- deleting the latest version makes the highest remaining one the latest; numbers are never
  given again (doc_documents.last_version_no);
- confirmation: the number of the version, or the beginning of the document ID (8 characters,
  or the whole ID), typed by the user; a reason, duplicate or erasure.

Deleting something that is already gone is not an error (a double click): `Gone`, the caller
shows "already deleted". A document the user cannot see is treated the same way, so the answer
never tells whether an invisible document exists.

Audit (identifiers, numbers, reason, file count; never a title, a file name or a note):
document.version_delete, document.delete; with "publish instead" also document.publish_version.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from baza_wiedzy.core.audit.service import Actor, record
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.web.i18n import N_
from baza_wiedzy.modules.documents import lifecycle
from baza_wiedzy.modules.documents.models import (
    STATUS_PUBLISHED,
    Document,
    FileDeletion,
    Version,
)
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.documents.visibility import visibility_clause

log = logging.getLogger(__name__)

PERMISSION = "documents.delete"
REASONS = ("duplicate", "erasure")


class DeletionError(Exception):
    """message: English gettext id shown to the user (never document data)."""

    status_code = 422

    def __init__(self, message: str, **values: object) -> None:
        super().__init__(message)
        self.message = message
        self.values = values


class NotAllowed(DeletionError):
    status_code = 403


class Gone(DeletionError):
    """Already deleted (or not visible): nothing to do."""

    status_code = 404


@dataclass(frozen=True)
class Deleted:
    document_id: uuid.UUID
    version_ids: list[uuid.UUID]
    storage_keys: list[str]
    document_deleted: bool
    published_instead: uuid.UUID | None = None  # a version published in the same transaction
    files: int = field(default=0)


def may_delete(user: CurrentUser) -> bool:
    return user.can(PERMISSION)


def short_id(document_id: uuid.UUID) -> str:
    """What the user types to confirm the deletion of a document."""
    return document_id.hex[:8]


def _confirms_document(typed: str, document_id: uuid.UUID) -> bool:
    value = typed.strip().lower()
    return value in (short_id(document_id), str(document_id), document_id.hex)


def _check_reason(reason: str) -> None:
    if reason not in REASONS:
        raise DeletionError(N_("Choose the reason for the deletion."))


def _locked(db: Session, user: CurrentUser, document_id: uuid.UUID) -> Document:
    if not may_delete(user):
        raise NotAllowed(N_("You are not allowed to do this with this document."))
    document = db.scalar(
        select(Document)
        .where(Document.id == document_id, visibility_clause(user))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if document is None:
        raise Gone(N_("The document does not exist (it may have been deleted already)."))
    return document


def _versions(db: Session, document_id: uuid.UUID) -> list[Version]:
    return list(
        db.scalars(
            select(Version)
            .where(Version.document_id == document_id)
            .order_by(Version.version_no)
            .with_for_update()
        )
    )


def _schedule(db: Session, keys: list[str]) -> None:
    for key in keys:
        db.merge(FileDeletion(storage_key=key))


def delete_version(
    db: Session,
    user: CurrentUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    confirm: str,
    reason: str,
    publish_instead: uuid.UUID | None = None,
    ip: str | None,
) -> Deleted:
    """Delete one version of a document that keeps at least one other (the caller commits,
    then calls `purge` with the storage keys)."""
    document = _locked(db, user, document_id)
    versions = _versions(db, document.id)
    version = next((v for v in versions if v.id == version_id), None)
    if version is None:
        raise Gone(N_("The version does not exist (it may have been deleted already)."))
    if len(versions) == 1:
        raise DeletionError(
            N_("This is the only version of the document. Delete the whole document instead.")
        )
    if confirm.strip() != str(version.version_no):
        raise DeletionError(
            N_("Type the number of the version (%(no)s) to confirm."), no=version.version_no
        )
    _check_reason(reason)
    remaining = [v for v in versions if v.id != version.id]
    instead: uuid.UUID | None = None
    previous_published = document.published_version_id
    if version.id == document.published_version_id:
        if document.status == STATUS_PUBLISHED:
            chosen = next((v for v in remaining if v.id == publish_instead), None)
            if chosen is None:
                raise DeletionError(
                    N_(
                        "This version is published. Choose another version to publish instead, "
                        "or unpublish the document first."
                    )
                )
            if not lifecycle.may(user, document, lifecycle.PUBLISH_VERSION):
                raise NotAllowed(N_("You are not allowed to do this with this document."))
            instead = chosen.id
            document.published_version_id = instead
            document.published_at, document.published_by = datetime.now(UTC), user.id
        else:
            # Archived after publication: the archive keeps no published version any more;
            # "Przywróć" makes a draft of the latest one, as it always does.
            document.published_version_id = None
    elif publish_instead is not None:
        raise DeletionError(N_("Only a published version is replaced by another one."))
    highest = max(v.version_no for v in versions)
    document.last_version_no = max(document.last_version_no or 0, highest)
    if version.id == document.latest_version_id:
        document.latest_version_id = max(remaining, key=lambda v: v.version_no).id
    document.updated_at = datetime.now(UTC)
    key, vid, number = version.storage_key, version.id, version.version_no
    db.flush()  # the document no longer points to the version
    db.execute(delete(Version).where(Version.id == vid))
    _schedule(db, [key])
    actor = Actor(user.id, user.username)
    if instead is not None:
        record(
            db, "document.publish_version", actor, entity_type="document",
            entity_id=document.id, ip=ip,
            details={"version_id": str(instead), "from": STATUS_PUBLISHED,
                     "to": STATUS_PUBLISHED, "previous_version_id": str(previous_published),
                     "source": "version_delete"},
        )  # fmt: skip
    record(
        db, "document.version_delete", actor, entity_type="document", entity_id=document.id,
        ip=ip,
        details={"version_id": str(vid), "version_no": number,
                 "reason": reason, "files": 1,
                 "latest_version_id": str(document.latest_version_id),
                 "published_version_id": str(document.published_version_id)
                 if document.published_version_id else None},
    )  # fmt: skip
    log.info(
        "document version deleted: document=%s version=%s version_no=%s reason=%s",
        document.id, vid, number, reason,
    )  # fmt: skip
    return Deleted(document.id, [vid], [key], False, instead, files=1)


def delete_document(
    db: Session,
    user: CurrentUser,
    document_id: uuid.UUID,
    *,
    confirm: str,
    reason: str,
    ip: str | None,
) -> Deleted:
    """Delete a document with every version (the caller commits, then calls `purge`)."""
    document = _locked(db, user, document_id)
    if not _confirms_document(confirm, document.id):
        raise DeletionError(
            N_("Type the beginning of the document ID (%(short)s) to confirm."),
            short=short_id(document.id),
        )
    _check_reason(reason)
    versions = _versions(db, document.id)
    keys = [v.storage_key for v in versions]
    status = document.status
    record(
        db, "document.delete", Actor(user.id, user.username), entity_type="document",
        entity_id=document.id, ip=ip,
        details={"version_ids": [str(v.id) for v in versions],
                 "version_nos": [v.version_no for v in versions], "status": status,
                 "reason": reason, "files": len(keys)},
    )  # fmt: skip
    # The document points to its versions (SET NULL) and the versions to the document
    # (CASCADE): one statement removes all; the cascade takes text, index, headers, categories.
    db.execute(delete(Document).where(Document.id == document.id))
    _schedule(db, keys)
    log.info(
        "document deleted: document=%s versions=%s status=%s reason=%s",
        document.id, len(versions), status, reason,
    )  # fmt: skip
    return Deleted(document.id, [v.id for v in versions], keys, True, files=len(keys))


def purge(db: Session, storage: LocalStorage, keys: list[str]) -> int:
    """After the commit of a deletion: remove the files, then their rows in
    doc_file_deletions (one short transaction; the caller passes a fresh session state).
    A file that cannot be removed keeps its row (attempts, error class) for storage-cleanup.
    Returns the number of keys done."""
    done = 0
    for key in keys:
        try:
            storage.remove(key)
        except OSError as exc:
            db.execute(
                update(FileDeletion)
                .where(FileDeletion.storage_key == key)
                .values(attempts=FileDeletion.attempts + 1, last_error=type(exc).__name__)
            )
            log.warning(
                "storage: file not removed, kept for storage-cleanup: key=%s error=%s",
                key, type(exc).__name__,
            )  # fmt: skip
            continue
        db.execute(delete(FileDeletion).where(FileDeletion.storage_key == key))
        done += 1
    db.commit()
    return done


def purge_pending(db: Session, storage: LocalStorage) -> tuple[int, int]:
    """storage-cleanup: every file whose deletion did not finish. (done, still failing)."""
    keys = list(db.scalars(select(FileDeletion.storage_key).order_by(FileDeletion.requested_at)))
    done = purge(db, storage, keys)
    return done, len(keys) - done


def unreferenced(
    db: Session, storage: LocalStorage, older_than_seconds: int
) -> tuple[list[str], int]:
    """Originals and preview directories older than the limit that no version refers to and
    that are not waiting in doc_file_deletions; and the number of keys looked at."""
    # Originals and preview directories (ADR-039); one key covers both.
    keys = list(
        dict.fromkeys(
            storage.original_keys(older_than_seconds) + storage.derived_keys(older_than_seconds)
        )
    )
    orphans: list[str] = []
    for start in range(0, len(keys), 1000):
        chunk = keys[start : start + 1000]
        known = set(db.scalars(select(Version.storage_key).where(Version.storage_key.in_(chunk))))
        known |= set(
            db.scalars(select(FileDeletion.storage_key).where(FileDeletion.storage_key.in_(chunk)))
        )
        orphans += [k for k in chunk if k not in known]
    return orphans, len(keys)


def missing_originals(db: Session, storage: LocalStorage) -> tuple[list[uuid.UUID], int]:
    """Versions whose original file is not in storage (the brake of `storage-cleanup --dry-run`
    after a restore, ADR-041), and the number of versions looked at."""
    rows = db.execute(select(Version.id, Version.storage_key)).all()
    return [vid for vid, key in rows if not storage.original_path(key).is_file()], len(rows)


def pending_file_deletions(db: Session) -> int:
    """Rows in doc_file_deletions (files of deleted versions still to be removed)."""
    return len(db.scalars(select(FileDeletion.storage_key)).all())
