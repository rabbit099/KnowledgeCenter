"""Tables of the documents module (prefix doc_). Created by documents_0002.

Lifecycle (Phase 3, documents_0004; lifecycle.py): draft -> published -> archived, with
"unpublish" (published -> draft) and "restore" (archived -> draft). published_version_id is the
version readers see; it is set while the document is published and kept while it is archived.
Versions (Phase 5 stage A, ADR-036, documents_0007): a document has versions 1..n; latest_version_id
is the newest upload, published_version_id the one readers see. A new version of a published
document waits until someone publishes it ("Opublikuj wersję N"); publishing an older version
restores it without copying the file.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from baza_wiedzy.core.db.base import Base

KINDS = ("pdf", "docx", "doc", "txt", "eml", "msg")
STATUS_DRAFT, STATUS_PUBLISHED, STATUS_ARCHIVED = "draft", "published", "archived"
PENDING, PROCESSING, DONE, FAILED, NEEDS_OCR = (
    "pending",
    "processing",
    "done",
    "failed",
    "needs_ocr",
)
PROCESSING_STATUSES = (PENDING, PROCESSING, DONE, FAILED, NEEDS_OCR)
# OCR of the scanned pages of a version (ADR-033).
OCR_NONE, OCR_QUEUED, OCR_RUNNING, OCR_DONE, OCR_FAILED, OCR_ON_HOLD, OCR_SKIPPED = (
    "none",
    "queued",
    "running",
    "done",
    "failed",
    "on_hold",
    "skipped",
)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Document(Base):
    __tablename__ = "doc_documents"
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'published', 'archived')", name="status"),
        CheckConstraint("title_source IN ('user', 'filename', 'subject')", name="title_source"),
        CheckConstraint(
            "status <> 'published' OR published_version_id IS NOT NULL", name="published_version"
        ),
        Index("ix_doc_documents_owner_id", "owner_id"),
        Index("ix_doc_documents_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(Text, nullable=False)
    # user (typed), filename (no title typed), subject (e-mail subject after processing)
    title_source: Mapped[str] = mapped_column(Text, nullable=False, server_default="user")
    description: Mapped[str | None] = mapped_column(Text)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=STATUS_DRAFT)
    latest_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("doc_versions.id", ondelete="SET NULL", use_alter=True)
    )
    published_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("doc_versions.id", ondelete="SET NULL", use_alter=True)
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Highest version number ever given (documents_0009): numbers of deleted versions are not
    # given again. NULL for documents from before; the next number is then max(version_no) + 1.
    last_version_no: Mapped[int | None] = mapped_column(Integer)
    # Title or description edited (documents_0007): search re-reads the metadata after this.
    metadata_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()

    def current_version_id(self) -> uuid.UUID | None:
        """The version shown, downloaded and (Phase 3) searched: the published one while the
        document is published or archived after publication, else the latest (drafts)."""
        if self.status != STATUS_DRAFT and self.published_version_id is not None:
            return self.published_version_id
        return self.latest_version_id


class Version(Base):
    __tablename__ = "doc_versions"
    __table_args__ = (
        CheckConstraint("kind IN ('pdf', 'docx', 'doc', 'txt', 'eml', 'msg')", name="kind"),
        CheckConstraint(
            "processing_status IN ('pending', 'processing', 'done', 'failed', 'needs_ocr')",
            name="processing_status",
        ),
        UniqueConstraint("document_id", "version_no"),
        Index("ix_doc_versions_sha256", "sha256"),
        Index("ix_doc_versions_processing_status", "processing_status"),
        CheckConstraint(
            "ocr_status IN ('none', 'queued', 'running', 'done', 'failed', 'on_hold', 'skipped')",
            name="ocr_status",
        ),
        Index(
            "ix_doc_versions_ocr_queue",
            "ocr_pages",
            "ocr_requested_at",
            postgresql_where=text("ocr_status = 'queued'"),
        ),
        CheckConstraint(
            "preview_status IN ('pending', 'ready', 'failed', 'skipped')", name="preview_status"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("doc_documents.id", ondelete="CASCADE"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    original_filename: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    uploaded_at: Mapped[datetime] = _now()
    processing_status: Mapped[str] = mapped_column(Text, nullable=False, server_default=PENDING)
    # Readable message for the user (English gettext id or a short text); details in the log.
    processing_error: Mapped[str | None] = mapped_column(Text)
    processing_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    page_count: Mapped[int | None] = mapped_column(Integer)
    ocr_applied: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    # OCR of the scanned pages (Phase 4 stage B, ADR-033): state, pages to recognise, queue
    # order, start of the running attempt, readable message of the last failure.
    ocr_status: Mapped[str] = mapped_column(Text, nullable=False, server_default=OCR_NONE)
    ocr_pages: Mapped[int | None] = mapped_column(Integer)
    ocr_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ocr_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ocr_error: Mapped[str | None] = mapped_column(Text)
    # The next OCR attempt ignores OCR_MAX_PAGES (CLI --ignore-page-limit, audited).
    ocr_override: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    note: Mapped[str | None] = mapped_column(Text)  # "what changed", typed with the version
    # Page previews of a PDF (Phase 5 stage D, ADR-039): NULL = none asked for.
    preview_status: Mapped[str | None] = mapped_column(Text)
    preview_pages: Mapped[int | None] = mapped_column(Integer)
    preview_truncated: Mapped[bool | None] = mapped_column(Boolean)
    preview_error: Mapped[str | None] = mapped_column(Text)  # English gettext id


class EmailMetadata(Base):
    __tablename__ = "doc_email_metadata"

    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("doc_versions.id", ondelete="CASCADE"), primary_key=True
    )
    subject: Mapped[str | None] = mapped_column(Text)
    from_addr: Mapped[str | None] = mapped_column(Text)
    to_addrs: Mapped[str | None] = mapped_column(Text)
    cc_addrs: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[str | None] = mapped_column(Text)


class Category(Base):
    """A flat category (Phase 5 stage B, ADR-037). `name` as typed (trimmed); `name_key` the
    name folded for uniqueness: lower case, Polish letters without diacritics, single spaces
    ("Umowy", "umowy" and "Umowy " are the same category; so are "Łódź" and "Lodz")."""

    __tablename__ = "doc_categories"
    __table_args__ = (UniqueConstraint("name_key"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    name_key: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _now()


class DocumentCategory(Base):
    """Assignment of a category to a document; removed with either of them."""

    __tablename__ = "doc_document_categories"
    __table_args__ = (
        # Filter and facet go from a category to its documents (the primary key serves the
        # other direction: the categories of a document).
        Index("ix_doc_document_categories_category_id_document_id", "category_id", "document_id"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("doc_documents.id", ondelete="CASCADE"), primary_key=True
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("doc_categories.id", ondelete="CASCADE"), primary_key=True
    )
    assigned_at: Mapped[datetime] = _now()


class FileDeletion(Base):
    """A stored file to be removed (Phase 5 stage C, ADR-038): written in the transaction that
    deletes its version, removed after the file is gone. Rows left behind (the file could not
    be removed) are retried by `baza-wiedzy storage-cleanup`."""

    __tablename__ = "doc_file_deletions"

    storage_key: Mapped[str] = mapped_column(Text, primary_key=True)
    requested_at: Mapped[datetime] = _now()
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)  # exception class only, never a path
