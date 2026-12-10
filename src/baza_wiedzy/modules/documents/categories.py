"""Categories (Phase 5 stage B, ADR-037): a flat list managed by holders of categories.manage,
several per document.

Names: trimmed, inner whitespace collapsed to one space, at most MAX_NAME characters, no control
or format characters. Unique without regard to letter case and Polish diacritics (`name_key`):
"Umowy", "umowy" and "UMÓWY"... are compared as "umowy"; "Łódź" and "Lodz" are the same name.
Sorted for people in Polish alphabetical order (`sort_key`, in Python: there are few).

Assigning: the people who may edit the document (versions.can_edit: the owner with
documents.upload, or documents.edit_any), on the document page together with the title and the
description, or from the command line (bulk, for an import). Everyone who sees a document sees
its categories (document page, search results).

Deleting a category that documents use needs a confirmation and removes the assignments.

Audit (identifiers only where documents are concerned): category.create (name),
category.rename (before, after), category.delete (name, assignments), and
document.categories_change (added, removed: category ids; source: page or cli) without category
names or titles. Category names are labels typed by administrators, never document content.
"""

from __future__ import annotations

import logging
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Subquery, delete, func, insert, select
from sqlalchemy.orm import Session

from baza_wiedzy.core.audit.service import Actor, record
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.web.i18n import N_
from baza_wiedzy.modules.documents.models import Category, Document, DocumentCategory
from baza_wiedzy.modules.documents.versions import NotAllowed, NotVisible, can_edit
from baza_wiedzy.modules.documents.visibility import visibility_clause

log = logging.getLogger(__name__)

MAX_NAME = 60
NONE = "none"  # the "without a category" choice of the search filter and facet

# Polish alphabet, with q, v and x where Polish dictionaries put them.
_ALPHABET = "aąbcćdeęfghijklłmnńoópqrsśtuvwxyzźż"
_ORDER = {ch: i for i, ch in enumerate(_ALPHABET)}
_FOLD = str.maketrans("ąćęłńóśźż", "acelnoszz")


class CategoryError(Exception):
    """message: English gettext id shown to the user (never document data)."""

    status_code = 422

    def __init__(self, message: str, **params: object) -> None:
        super().__init__(message)
        self.message = message
        self.params = params


class CategoryInUse(CategoryError):
    def __init__(self, assignments: int) -> None:
        super().__init__(
            N_("%(n)s document(s) use this category; confirm to delete it."), n=assignments
        )
        self.assignments = assignments


def clean_name(raw: str) -> str:
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in raw if ch not in " \t"):
        raise CategoryError(N_("The name must not contain control characters."))
    name = " ".join(raw.split())
    if not name:
        raise CategoryError(N_("The name must not be empty."))
    if len(name) > MAX_NAME:
        raise CategoryError(N_("The name is too long (at most %(n)s characters)."), n=MAX_NAME)
    return name


def name_key(name: str) -> str:
    """Folded for uniqueness: lower case, Polish letters without diacritics, single spaces."""
    return " ".join(name.split()).casefold().translate(_FOLD)


def sort_key(name: str) -> tuple[Any, ...]:
    """Polish alphabetical order (a < ą < b ... < ż), digits first, case only as a tie-break."""
    folded = name.casefold()
    letters = tuple(
        (0, ord(ch)) if ch.isdigit() else (1, _ORDER[ch]) if ch in _ORDER else (2, ord(ch))
        for ch in folded
    )
    return (letters, name)


def sorted_categories[T](items: Iterable[T], name: Any = lambda c: c.name) -> list[T]:
    return sorted(items, key=lambda c: sort_key(name(c)))


def all_categories(db: Session) -> list[Category]:
    return sorted_categories(db.scalars(select(Category)))


def assignment_counts(db: Session) -> dict[uuid.UUID, int]:
    """Category -> number of documents (every document: for categories.manage only)."""
    rows = db.execute(
        select(DocumentCategory.category_id, func.count()).group_by(DocumentCategory.category_id)
    )
    return {row[0]: int(row[1]) for row in rows}


def _taken(db: Session, key: str, *, other_than: uuid.UUID | None = None) -> bool:
    query = select(Category.id).where(Category.name_key == key)
    if other_than is not None:
        query = query.where(Category.id != other_than)
    return db.scalar(query) is not None


def _exists_error() -> CategoryError:
    return CategoryError(
        N_("A category with this name already exists (letter case and Polish characters do not "
           "count).")
    )  # fmt: skip


def create(db: Session, actor: Actor, raw_name: str, *, ip: str | None) -> Category:
    name = clean_name(raw_name)
    key = name_key(name)
    if _taken(db, key):
        raise _exists_error()
    category = Category(name=name, name_key=key)
    db.add(category)
    db.flush()
    record(
        db, "category.create", actor, entity_type="category", entity_id=category.id, ip=ip,
        details={"name": name},
    )  # fmt: skip
    log.info("category created: category=%s", category.id)
    return category


def rename(db: Session, actor: Actor, category: Category, raw_name: str, *, ip: str | None) -> bool:
    """False: the name did not change."""
    name = clean_name(raw_name)
    if name == category.name:
        return False
    key = name_key(name)
    if _taken(db, key, other_than=category.id):
        raise _exists_error()
    before = category.name
    category.name, category.name_key = name, key
    record(
        db, "category.rename", actor, entity_type="category", entity_id=category.id, ip=ip,
        details={"before": before, "after": name},
    )  # fmt: skip
    log.info("category renamed: category=%s", category.id)
    return True


def delete_category(
    db: Session, actor: Actor, category: Category, *, confirmed: bool, ip: str | None
) -> int:
    """Number of assignments removed with the category."""
    used = int(
        db.scalar(
            select(func.count())
            .select_from(DocumentCategory)
            .where(DocumentCategory.category_id == category.id)
        )
        or 0
    )
    if used and not confirmed:
        raise CategoryInUse(used)
    record(
        db, "category.delete", actor, entity_type="category", entity_id=category.id, ip=ip,
        details={"name": category.name, "assignments": used},
    )  # fmt: skip
    db.delete(category)  # the assignments go with it (ON DELETE CASCADE)
    db.flush()
    log.info("category deleted: category=%s assignments=%s", category.id, used)
    return used


@dataclass(frozen=True)
class Change:
    added: list[uuid.UUID]
    removed: list[uuid.UUID]

    def __bool__(self) -> bool:
        return bool(self.added or self.removed)


def ids_of(db: Session, document_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        db.scalars(
            select(DocumentCategory.category_id).where(DocumentCategory.document_id == document_id)
        )
    )


def _existing(db: Session, category_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    wanted = set(category_ids)
    if not wanted:
        return set()
    found = set(db.scalars(select(Category.id).where(Category.id.in_(wanted))))
    if found != wanted:
        raise CategoryError(N_("A chosen category no longer exists. Reload the page."))
    return found


def _apply(
    db: Session,
    actor: Actor,
    document_id: uuid.UUID,
    *,
    add: set[uuid.UUID],
    remove: set[uuid.UUID],
    source: str,
    ip: str | None,
) -> Change:
    current = ids_of(db, document_id)
    added = sorted(add - current)
    removed = sorted(remove & current)
    if added:
        db.execute(
            insert(DocumentCategory),
            [{"document_id": document_id, "category_id": c} for c in added],
        )
    if removed:
        db.execute(
            delete(DocumentCategory).where(
                DocumentCategory.document_id == document_id,
                DocumentCategory.category_id.in_(removed),
            )
        )
    change = Change(added=added, removed=removed)
    if change:
        record(
            db, "document.categories_change", actor, entity_type="document",
            entity_id=document_id, ip=ip,
            details={"added": [str(c) for c in added], "removed": [str(c) for c in removed],
                     "source": source},
        )  # fmt: skip
        log.info(
            "document categories changed: document=%s added=%d removed=%d source=%s",
            document_id, len(added), len(removed), source,
        )  # fmt: skip
    return change


def set_for_document(
    db: Session,
    user: CurrentUser,
    document_id: uuid.UUID,
    category_ids: Iterable[uuid.UUID],
    *,
    ip: str | None,
) -> Change:
    """The document gets exactly these categories (the form on the document page)."""
    document = db.scalar(
        select(Document)
        .where(Document.id == document_id, visibility_clause(user))
        .with_for_update()
    )
    if document is None:
        raise NotVisible(N_("The document does not exist or you cannot see it."))
    if not can_edit(user, document):
        raise NotAllowed(N_("You are not allowed to do this with this document."))
    wanted = _existing(db, category_ids)
    current = ids_of(db, document_id)
    return _apply(
        db, Actor(user.id, user.username), document_id,
        add=wanted, remove=current - wanted, source="page", ip=ip,
    )  # fmt: skip


def assign_many(
    db: Session,
    actor: Actor,
    document_ids: Iterable[uuid.UUID],
    category_ids: Iterable[uuid.UUID],
    *,
    remove: bool = False,
) -> tuple[int, int]:
    """Command line (bulk, for an import): add (or remove) categories to many documents, one
    audit entry per changed document (source cli). Returns (changed, unchanged) documents.
    Unknown document ids raise CategoryError before anything is changed."""
    wanted = _existing(db, category_ids)
    ids = list(dict.fromkeys(document_ids))
    found = set(db.scalars(select(Document.id).where(Document.id.in_(ids)))) if ids else set()
    missing = [d for d in ids if d not in found]
    if missing:
        raise CategoryError(N_("No document with ID %(id)s."), id=str(missing[0]))
    changed = 0
    for document_id in ids:
        change = _apply(
            db, actor, document_id,
            add=set() if remove else wanted, remove=wanted if remove else set(),
            source="cli", ip=None,
        )  # fmt: skip
        changed += bool(change)
    return changed, len(ids) - changed


def categories_of(
    db: Session, document_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
    """Document -> its categories (id, name) in Polish order. The caller has already checked
    that the user may see these documents."""
    ids = list(document_ids)
    result: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {d: [] for d in ids}
    if not ids:
        return result
    rows = db.execute(
        select(DocumentCategory.document_id, Category.id, Category.name)
        .join(Category, Category.id == DocumentCategory.category_id)
        .where(DocumentCategory.document_id.in_(ids))
    )
    for document_id, category_id, name in rows:
        result[document_id].append((category_id, name))
    return {d: sorted_categories(v, name=lambda c: c[1]) for d, v in result.items()}


def category_links(name: str = "category_links") -> Subquery:
    """SQL for search (facet): document_id, category_id of every assignment. Search joins it only
    to documents it got from search_scope, so it never sees more than that. Each call gives an
    independent subquery (one per use in a statement)."""
    return select(DocumentCategory.document_id, DocumentCategory.category_id).subquery(name)


def find_by_name(db: Session, raw_name: str) -> Category | None:
    return db.scalar(select(Category).where(Category.name_key == name_key(raw_name)))
