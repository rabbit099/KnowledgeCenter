"""Duplicate report (Phase 5 stage C, ADR-038): groups of documents whose latest versions have
the same SHA-256, for holders of documents.edit_any, always inside the visibility of the person
looking (visibility_clause in the SQL), so the report never shows a document they cannot see.

Archived documents are left out unless asked for ("pokaż także zarchiwizowane"), so a group
disappears once its duplicates are archived. The default action "keep this one, archive the
others" uses the lifecycle (document.archive per document, reversible with "Przywróć"); hard
deletion is a separate action on the deletion page (documents.delete).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from baza_wiedzy.core.db.models import User
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.web.i18n import N_
from baza_wiedzy.modules.documents import lifecycle
from baza_wiedzy.modules.documents.models import (
    STATUS_ARCHIVED,
    STATUS_PUBLISHED,
    Document,
    Version,
)
from baza_wiedzy.modules.documents.visibility import visibility_clause

PERMISSION = "documents.edit_any"
PAGE_SIZE = 20


@dataclass(frozen=True)
class Member:
    document_id: uuid.UUID
    title: str
    status: str
    owner: str | None  # only for those who see authors (ADR-030)
    version_no: int
    filename: str
    kind: str
    size_bytes: int
    uploaded_at: datetime
    created_at: datetime


@dataclass(frozen=True)
class Group:
    sha256: str
    members: list[Member]
    keep: uuid.UUID  # suggested: the oldest published document, else the oldest one


@dataclass(frozen=True)
class Report:
    groups: list[Group]
    total: int  # groups
    page: int
    pages: int


class DuplicateError(Exception):
    status_code = 409

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _base(user: CurrentUser, include_archived: bool) -> Select[uuid.UUID, str]:
    query = (
        select(Document.id.label("document_id"), Version.sha256.label("sha256"))
        .join(Version, Version.id == Document.latest_version_id)
        .where(visibility_clause(user))
    )
    if not include_archived:
        query = query.where(Document.status != STATUS_ARCHIVED)
    return query


def report(
    db: Session, user: CurrentUser, *, include_archived: bool = False, page: int = 1
) -> Report:
    base = _base(user, include_archived).subquery("visible")
    groups_q = (
        select(
            base.c.sha256,
            func.count().label("n"),
            func.count().over().label("total"),
        )
        .group_by(base.c.sha256)
        .having(func.count() > 1)
        .order_by(func.count().desc(), base.c.sha256)
        .limit(PAGE_SIZE)
        .offset((max(1, page) - 1) * PAGE_SIZE)
    )
    rows = db.execute(groups_q).all()
    total = int(rows[0].total) if rows else 0
    if not rows and page > 1:
        total = int(
            db.scalar(
                select(func.count()).select_from(
                    select(base.c.sha256)
                    .group_by(base.c.sha256)
                    .having(func.count() > 1)
                    .subquery()
                )
            )
            or 0
        )
    shas = [r.sha256 for r in rows]
    members = _members(db, user, shas, include_archived)
    groups = []
    for sha in shas:
        found = members.get(sha, [])
        if len(found) < 2:
            continue
        published = [m for m in found if m.status == STATUS_PUBLISHED]
        keep = min(published or found, key=lambda m: m.created_at).document_id
        groups.append(Group(sha, found, keep))
    return Report(groups, total, max(1, page), -(-total // PAGE_SIZE) if total else 0)


def _members(
    db: Session, user: CurrentUser, shas: list[str], include_archived: bool
) -> dict[str, list[Member]]:
    if not shas:
        return {}
    # documents.edit_any (the permission of the report) is one of the codes that see authors
    # (ADR-030); anyone else gets only their own name.
    authors = user.can(PERMISSION)
    owner = func.coalesce(User.display_name, User.username)
    query = (
        select(Document, Version, owner.label("owner"))
        .join(Version, Version.id == Document.latest_version_id)
        .join(User, User.id == Document.owner_id)
        .where(Version.sha256.in_(shas), visibility_clause(user))
        .order_by(Document.created_at, Document.id)
    )
    if not include_archived:
        query = query.where(Document.status != STATUS_ARCHIVED)
    result: dict[str, list[Member]] = {}
    for document, version, owner_name in db.execute(query):
        result.setdefault(version.sha256, []).append(
            Member(
                document_id=document.id,
                title=document.title,
                status=document.status,
                owner=owner_name if authors or document.owner_id == user.id else None,
                version_no=version.version_no,
                filename=version.original_filename,
                kind=version.kind,
                size_bytes=version.size_bytes,
                uploaded_at=version.uploaded_at,
                created_at=document.created_at,
            )
        )
    return result


def archive_others(
    db: Session,
    user: CurrentUser,
    *,
    sha256: str,
    keep: uuid.UUID,
    shown: dict[uuid.UUID, str],
    ip: str | None,
) -> list[uuid.UUID]:
    """Archive every document of the group except `keep` (the caller commits; events none:
    archiving changes no searched version). `shown`: document -> status as the page showed
    them; a document added or changed since is refused (the page was stale), so nothing is
    archived that the user did not see."""
    if keep not in shown:
        raise DuplicateError(N_("Choose the document to keep."))
    current = {
        row.document_id: row
        for row in db.execute(
            select(Document.id.label("document_id"), Document.status)
            .join(Version, Version.id == Document.latest_version_id)
            .where(Version.sha256 == sha256, visibility_clause(user))
        )
    }
    # Unshown archived members are fine (the default view hides them); anything else that is
    # missing, new or changed means the page was stale.
    unshown = {d for d, row in current.items() if d not in shown and row.status != STATUS_ARCHIVED}
    if (
        unshown
        or set(shown) - set(current)
        or any(current[d].status != s for d, s in shown.items())
    ):
        raise DuplicateError(
            N_("The group has changed in the meantime. Check it again and repeat the action.")
        )
    archived = []
    for document_id, status in sorted(shown.items()):
        if document_id == keep or status == STATUS_ARCHIVED:
            continue
        lifecycle.apply(db, user, document_id, lifecycle.ARCHIVE, expected_status=status, ip=ip)
        archived.append(document_id)
    return archived
