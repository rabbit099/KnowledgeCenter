"""What search may look at, provided by the owner of the documents (ADR-026).

`search_scope` is an SQL subquery with one row per document the user may see (visibility_clause)
and the version that is searched for it (`Document.current_version_id` in SQL), plus the
columns that search filters and shows. Search joins its index to this subquery, so visibility,
the choice of version and the filters stay in SQL and in this module. Processing that failed
takes the version out of search (decision of Phase 3, backlog): its text may be missing or old.

Categories (Phase 5 stage B, ADR-037) are a filter of the scope (EXISTS on the assignments,
any of the chosen categories, or none at all); they are not copied into the search index, so
assigning or renaming a category needs no reindex.

`index_metadata` gives search the fields it copies into its own index (title, file name,
e-mail headers) when a version is (re)indexed.

Indexable versions (Phase 5, ADR-036): search keeps index rows only for the latest and the
published version of each document (the only ones a search can ever look at: drafts search the
latest, published and archived documents the published one). Older versions keep their
extracted text in ingestion, so publishing one again indexes it without a new extraction.
`indexable_version_ids` is the same rule as an SQL subquery, so a clean-up statement decides on
the state at the moment it runs (no race with a version published or uploaded meanwhile).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, Subquery, and_, case, exists, func, select, union
from sqlalchemy.orm import Session

from baza_wiedzy.core.db.models import User
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.modules.documents.models import (
    FAILED,
    STATUS_ARCHIVED,
    STATUS_DRAFT,
    Document,
    DocumentCategory,
    EmailMetadata,
    Version,
)
from baza_wiedzy.modules.documents.visibility import visibility_clause

KIND_GROUPS: dict[str, tuple[str, ...]] = {
    "pdf": ("pdf",),
    "word": ("doc", "docx"),
    "email": ("eml", "msg"),
    "text": ("txt",),
}


@dataclass(frozen=True)
class ScopeFilters:
    kinds: tuple[str, ...] = ()  # keys of KIND_GROUPS; empty: all
    owner_id: uuid.UUID | None = None
    since: datetime | None = None  # document date >= since (UTC)
    before: datetime | None = None  # document date < before (UTC)
    include_archived: bool = False
    # Phase 5 stage B (ADR-037): documents with ANY of these categories (OR); `uncategorised`:
    # documents without a category (the caller never combines the two).
    categories: tuple[uuid.UUID, ...] = ()
    uncategorised: bool = False


def current_version_column() -> ColumnElement[Any]:
    """Document.current_version_id() as an SQL expression on doc_documents."""
    return case(
        (
            and_(Document.status != STATUS_DRAFT, Document.published_version_id.is_not(None)),
            Document.published_version_id,
        ),
        else_=Document.latest_version_id,
    )


def search_scope(user: CurrentUser, filters: ScopeFilters) -> Subquery:
    """Columns: document_id, version_id, status, owner_id, owner_name, title, kind, filename,
    doc_date (e-mail: sent date, else upload time)."""
    doc_date = func.coalesce(EmailMetadata.sent_at, Version.uploaded_at)
    query = (
        select(
            Document.id.label("document_id"),
            Version.id.label("version_id"),
            Document.status.label("status"),
            Document.owner_id.label("owner_id"),
            func.coalesce(User.display_name, User.username).label("owner_name"),
            Document.title.label("title"),
            Version.kind.label("kind"),
            Version.original_filename.label("filename"),
            doc_date.label("doc_date"),
        )
        .join(Version, Version.id == current_version_column())
        .join(User, User.id == Document.owner_id)
        .outerjoin(EmailMetadata, EmailMetadata.version_id == Version.id)
        .where(visibility_clause(user), Version.processing_status != FAILED)
    )
    if not filters.include_archived:
        query = query.where(Document.status != STATUS_ARCHIVED)
    if filters.kinds:
        kinds = [k for group in filters.kinds for k in KIND_GROUPS.get(group, ())]
        query = query.where(Version.kind.in_(kinds))
    if filters.owner_id is not None:
        query = query.where(Document.owner_id == filters.owner_id)
    if filters.since is not None:
        query = query.where(doc_date >= filters.since)
    if filters.before is not None:
        query = query.where(doc_date < filters.before)
    if filters.categories:
        query = query.where(
            exists().where(
                DocumentCategory.document_id == Document.id,
                DocumentCategory.category_id.in_(filters.categories),
            )
        )
    elif filters.uncategorised:
        query = query.where(~exists().where(DocumentCategory.document_id == Document.id))
    return query.subquery("scope")


@dataclass(frozen=True)
class IndexMetadata:
    document_id: uuid.UUID
    title: str
    filename: str
    kind: str
    subject: str | None
    sender: str | None
    recipients: str | None
    indexable: bool = True  # the latest or the published version of its document


def index_metadata(db: Session, version_id: uuid.UUID) -> IndexMetadata | None:
    row = db.execute(
        select(Document, Version, EmailMetadata)
        .join(Version, Version.document_id == Document.id)
        .outerjoin(EmailMetadata, EmailMetadata.version_id == Version.id)
        .where(Version.id == version_id)
    ).first()
    if row is None:
        return None
    document, version, email = row
    recipients = ", ".join(v for v in (email.to_addrs, email.cc_addrs) if v) if email else None
    indexable = version.id in (document.latest_version_id, document.published_version_id)
    return IndexMetadata(
        document_id=document.id,
        title=document.title,
        filename=version.original_filename,
        kind=version.kind,
        subject=email.subject if email else None,
        sender=email.from_addr if email else None,
        recipients=recipients or None,
        indexable=indexable,
    )


def indexable_version_ids() -> Select[Any]:
    """SQL: ids of the versions search keeps in its index (latest and published ones)."""
    latest = select(Document.latest_version_id.label("version_id")).where(
        Document.latest_version_id.is_not(None)
    )
    published = select(Document.published_version_id.label("version_id")).where(
        Document.published_version_id.is_not(None)
    )
    return select(union(latest, published).subquery().c.version_id)


def indexable_versions(db: Session) -> dict[uuid.UUID, datetime | None]:
    """Indexable version -> time of the last metadata change of its document (None: never
    edited). For search-check and the worker start (rows with an old title)."""
    rows = db.execute(
        select(Version.id, Document.metadata_changed_at)
        .join(Document, Document.id == Version.document_id)
        .where(Version.id.in_(indexable_version_ids()))
    )
    return {row[0]: row[1] for row in rows}


def indexable_versions_of(db: Session, document_id: uuid.UUID) -> list[uuid.UUID]:
    document = db.get(Document, document_id)
    if document is None:
        return []
    ids = [document.latest_version_id, document.published_version_id]
    return list(dict.fromkeys(v for v in ids if v is not None))


def visible_owners(db: Session, user: CurrentUser) -> list[tuple[uuid.UUID, str]]:
    """Owners of documents this user can see (the "author" filter), sorted by name."""
    name = func.coalesce(User.display_name, User.username)
    rows = db.execute(
        select(User.id, name)
        .join(Document, Document.owner_id == User.id)
        .where(visibility_clause(user))
        .distinct()
        .order_by(name)
    )
    return [(row[0], str(row[1])) for row in rows]
