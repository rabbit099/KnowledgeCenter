"""Keeping the index in step with ingestion (ADR-020, ADR-026).

- `index_version` replaces all index rows of one version in the caller's transaction, under an
  advisory lock of that version (two deliveries of the same event never interleave). Parts
  without text are skipped (a scanned page before OCR). Idempotent: the event
  document.version.extracted is delivered at least once.
- `on_extracted` is the event handler (worker and CLI; the event comes from the ingestion
  outbox, so a failure here leaves the event undelivered and it is delivered again).
- `index_missing` indexes every extracted version that has no index rows (worker start, CLI).
- `check` compares the index with ingestion (numbers of parts with text) and lists the
  differences by identifier only.

Which versions are indexed (Phase 5, ADR-036): only the latest and the published version of each
document (`documents.indexable_version_ids`). `index_version` of any other version removes its
rows instead; `prune_document` removes the rows of versions of a document that are no longer
indexable, deciding in the DELETE statement itself on the state at that moment, so a version
published or uploaded meanwhile never loses its rows. Old versions keep their text in ingestion:
publishing one again (`refresh_document`, after document.published) indexes it from ing_parts,
without a new extraction. A title or description edit (document.metadata.changed) is picked up
by `refresh_document` too; rows indexed before the last edit count as stale in `check`.

Nothing here logs text, titles or file names.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from baza_wiedzy.core.runtime import Runtime
from baza_wiedzy.modules.documents.services import api as documents
from baza_wiedzy.modules.ingestion.services import api as ingestion
from baza_wiedzy.modules.search.identifiers import fold, index_terms
from baza_wiedzy.modules.search.models import SearchDocument, SearchPart
from baza_wiedzy.modules.search.snippets import strip_sentinels

log = logging.getLogger(__name__)

_FILENAME_SEPARATORS = re.compile(r"[._\-()\[\]]+")


def _filename_words(name: str) -> str:
    """ "plan-ewakuacji_budynek-B.pdf" -> "plan ewakuacji budynek B pdf" (the text parser
    would keep the whole name as one token)."""
    return " ".join(_FILENAME_SEPARATORS.sub(" ", name).split())


def index_version(db: Session, version_id: uuid.UUID) -> int | None:
    """Replace the rows of a version; number of indexed parts, None if the version is gone or
    not indexable (neither the latest nor the published version: its rows are removed)."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"srch:{version_id}"})
    meta = documents.index_metadata(db, version_id)
    db.execute(delete(SearchPart).where(SearchPart.version_id == version_id))
    db.execute(delete(SearchDocument).where(SearchDocument.version_id == version_id))
    if meta is None or not meta.indexable:
        return None
    count = 0
    for part in ingestion.parts_of(db, version_id):
        content = strip_sentinels(part.text)
        if not content.strip():
            continue
        db.add(
            SearchPart(
                version_id=version_id,
                document_id=meta.document_id,
                seq=part.seq,
                part_type=part.part_type,
                origin=part.origin,
                page_no=part.page_no,
                chunk_no=part.chunk_no,
                language=part.language,
                text_content=content,
                ident_terms=index_terms(content),
                ocr_applied=part.ocr_applied,
            )
        )
        count += 1
    meta_a = " ".join(v for v in (meta.title, meta.subject) if v)
    meta_b = " ".join(
        v for v in (_filename_words(meta.filename), meta.sender, meta.recipients) if v
    )
    db.add(
        SearchDocument(
            version_id=version_id,
            document_id=meta.document_id,
            meta_a=strip_sentinels(meta_a),
            meta_b=strip_sentinels(meta_b),
            ident_terms=index_terms(f"{meta_a} {meta.filename} {meta_b}"),
            meta_fold=fold(f"{meta_a} {meta_b}"),
        )
    )
    db.flush()
    return count


def prune_document(db: Session, document_id: uuid.UUID) -> int:
    """Remove the rows of versions of a document that are neither its latest nor its published
    version; number of versions whose rows were removed."""
    keep = documents.indexable_version_ids()
    removed = db.execute(
        delete(SearchDocument)
        .where(SearchDocument.document_id == document_id, SearchDocument.version_id.not_in(keep))
        .returning(SearchDocument.version_id)
    ).all()
    db.execute(
        delete(SearchPart).where(
            SearchPart.document_id == document_id, SearchPart.version_id.not_in(keep)
        )
    )
    return len(removed)


def refresh_document(db: Session, document_id: uuid.UUID) -> int:
    """(Re)index the indexable versions of a document and prune the others; number of versions
    indexed. After a publication (also of an older version) and a metadata edit."""
    indexed = 0
    for version_id in documents.indexable_versions_of(db, document_id):
        if index_version(db, version_id) is not None:
            indexed += 1
    prune_document(db, document_id)
    return indexed


def on_extracted(payload: Mapping[str, Any]) -> None:
    from baza_wiedzy.core import runtime

    version_id = uuid.UUID(str(payload["version_id"]))
    with runtime.current().session_factory.begin() as db:
        count = index_version(db, version_id)
        meta = documents.index_metadata(db, version_id)
        if meta is not None:
            prune_document(db, meta.document_id)
    log.info("search: indexed version=%s parts=%s", version_id, count)


def indexed_counts(db: Session) -> dict[uuid.UUID, int]:
    """Versions with a metadata row -> number of indexed parts."""
    rows = db.execute(
        select(SearchDocument.version_id, func.count(SearchPart.id))
        .outerjoin(SearchPart, SearchPart.version_id == SearchDocument.version_id)
        .group_by(SearchDocument.version_id)
    )
    return {row[0]: int(row[1]) for row in rows}


@dataclass
class CheckResult:
    versions: int = 0
    missing: list[uuid.UUID] = field(default_factory=list)  # extracted, not indexed
    different: list[uuid.UUID] = field(default_factory=list)  # numbers of parts differ
    # indexed, but no longer extracted or no longer indexable (an older version)
    orphaned: list[uuid.UUID] = field(default_factory=list)
    stale: list[uuid.UUID] = field(default_factory=list)  # indexed before the last metadata edit

    @property
    def ok(self) -> bool:
        return not (self.missing or self.different or self.orphaned or self.stale)


def indexed_times(db: Session) -> dict[uuid.UUID, datetime]:
    rows = db.execute(select(SearchDocument.version_id, SearchDocument.indexed_at))
    return {row[0]: row[1] for row in rows}


def check(db: Session) -> CheckResult:
    """Extracted AND indexable versions against the index (versions counts those)."""
    indexable = documents.indexable_versions(db)
    extracted = ingestion.text_part_counts(db)
    expected = {v: n for v, n in extracted.items() if v in indexable}
    indexed = indexed_counts(db)
    times = indexed_times(db)
    result = CheckResult(versions=len(expected))
    for version_id, count in expected.items():
        if version_id not in indexed:
            result.missing.append(version_id)
        elif indexed[version_id] != count:
            result.different.append(version_id)
        else:
            changed = indexable.get(version_id)
            if changed is not None and times[version_id] < changed:
                result.stale.append(version_id)
    result.orphaned = [v for v in indexed if v not in expected]
    return result


def index_many(factory: sessionmaker[Session], version_ids: list[uuid.UUID]) -> int:
    """Index versions one transaction each; returns how many were indexed."""
    done = 0
    for version_id in version_ids:
        with factory.begin() as db:
            if index_version(db, version_id) is not None:
                done += 1
    return done


def remove_orphans(factory: sessionmaker[Session], version_ids: list[uuid.UUID]) -> None:
    """Remove the rows of versions found orphaned by `check`. A version that became indexable
    since (published again, for example) keeps its rows: the condition is evaluated again in
    the DELETE statement; its rows are deleted only if it is still not indexable or its text
    is gone."""
    if not version_ids:
        return
    with factory.begin() as db:
        removable = SearchDocument.version_id.not_in(documents.indexable_version_ids()) | (
            SearchDocument.version_id.not_in(ingestion.extracted_version_ids_select())
        )
        removed = [
            row[0]
            for row in db.execute(
                delete(SearchDocument)
                .where(SearchDocument.version_id.in_(version_ids), removable)
                .returning(SearchDocument.version_id)
            )
        ]
        if removed:
            db.execute(delete(SearchPart).where(SearchPart.version_id.in_(removed)))


def index_missing(factory: sessionmaker[Session]) -> int:
    with factory() as db:
        result = check(db)
    return index_many(factory, [*result.missing, *result.stale])


STARTUP_LOCK = 0x53524348  # "SRCH": one worker process indexes at start, the others skip


def on_worker_start(rt: Runtime) -> None:
    """Startup hook: index what is missing (a new installation of search, lost events).

    Every worker process runs its startup hooks; only the one that gets the advisory lock
    indexes, the others skip at once (no race, no duplicate work). Lock and indexing use ONE
    connection (a session bound to it), because the worker's pool has two per process and the
    job thread may need both meanwhile (ADR-026).
    """
    with rt.engine.connect() as conn:
        got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": STARTUP_LOCK}).scalar()
        conn.commit()
        if not got:
            log.info("search: startup indexing runs in another worker process; skipped here")
            return
        indexed = 0
        try:
            with Session(bind=conn) as db:
                result = check(db)
                db.commit()
                for version_id in [*result.missing, *result.stale]:
                    if index_version(db, version_id) is not None:
                        indexed += 1
                    db.commit()
                for version_id in result.orphaned:  # older versions, removed text
                    meta = documents.index_metadata(db, version_id)
                    if meta is None or not meta.indexable:
                        index_version(db, version_id)  # removes the rows under its lock
                    db.commit()
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": STARTUP_LOCK})
            conn.commit()
    if indexed:
        log.info("search: indexed %s version(s) missing from the index", indexed)
