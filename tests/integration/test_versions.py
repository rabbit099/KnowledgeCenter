"""Versions of a document, their publication and the search index (Phase 5 stage A, ADR-036).

Covers: a new version of a published document waits for publication (readers keep seeing and
finding the published one); "publish this version" switches to the new version and back to an
older one (restore) without a new extraction; only the latest and the published version stay in
the index, and the clean-up never removes rows of a version that became indexable meanwhile;
permissions of every new action; identical files; title and description; OCR of a version that
stops being the latest; audit entries. All data is synthetic.
"""

from __future__ import annotations

import random
import string
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from baza_wiedzy.core import runtime
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.db.models import AuditEntry
from baza_wiedzy.core.events import DOCUMENT_METADATA_CHANGED, DOCUMENT_PUBLISHED
from baza_wiedzy.core.registry import load_registry
from baza_wiedzy.main import create_app
from baza_wiedzy.modules.documents import processing
from baza_wiedzy.modules.documents.models import Document, Version
from baza_wiedzy.modules.ingestion import pipeline
from baza_wiedzy.modules.ingestion import tasks as ingestion_tasks
from baza_wiedzy.modules.ingestion.models import Part, Result
from baza_wiedzy.modules.search import indexer
from baza_wiedzy.modules.search import tasks as search_tasks
from baza_wiedzy.modules.search.models import SearchDocument, SearchPart
from web_helpers import csrf, login, make_user

pytestmark = pytest.mark.integration


def word() -> str:
    """A unique synthetic word (letters only), so tests never see each other's documents."""
    return "".join(random.choices(string.ascii_lowercase, k=12))


@pytest.fixture(scope="module")
def app(migrated: Settings) -> Iterator[FastAPI]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ingestion_tasks, "enqueue", lambda *a, **k: None)  # tests process directly
        refreshes: list[str] = []
        patch.setattr(search_tasks.refresh_document, "send", refreshes.append)
        app = create_app(
            migrated.model_copy(update={"db_pool_size": 4, "db_max_overflow": 0}),
            setup_logging=False,
        )
        app.state.refreshes = refreshes
        app.state.events_seen = []
        for event in (DOCUMENT_PUBLISHED, DOCUMENT_METADATA_CHANGED):
            app.state.events.subscribe(
                event, lambda p, e=event: app.state.events_seen.append((e, dict(p)))
            )
        yield app
        app.state.engine.dispose()  # free the connections for the next modules


@pytest.fixture(scope="module")
def rt(migrated: Settings) -> Iterator[runtime.Runtime]:
    worker_settings = migrated.model_copy(update={"db_pool_size": 2})
    current = runtime.build(worker_settings, load_registry(worker_settings.enabled_modules))
    runtime.install(current)
    yield current
    runtime.install(None)
    current.close()


CUSTOM = {
    "publish_any": {"documents.read", "documents.read_drafts", "documents.publish_any"},
    "edit_any": {"documents.read", "documents.read_drafts", "documents.edit_any"},
    "uploader": {"documents.read", "documents.upload"},
}


@pytest.fixture(scope="module")
def clients(app: FastAPI) -> dict[str, TestClient]:
    users = {
        "owner": make_user(app, "publisher"),
        "other_publisher": make_user(app, "publisher"),
        "reader": make_user(app, "reader"),
        "admin": make_user(app, "admin"),
        **{name: make_user(app, custom_codes=codes) for name, codes in CUSTOM.items()},
    }
    app.state.users = users
    return {name: login(app, user) for name, user in users.items()}


def text_file(*words: str) -> bytes:
    return f"Notatka testowa {' '.join(words)} {uuid.uuid4().hex}.\n".encode()


def upload(c: TestClient, data: bytes, name: str = "notatka.txt") -> uuid.UUID:
    response: httpx.Response = c.post(
        "/documents/upload",
        files={"file": (name, data, "application/octet-stream")},
        headers={"HX-Request": "true", "X-CSRF-Token": csrf(c, "/documents/upload")},
        follow_redirects=False,
    )
    assert response.status_code == 204, response.text
    return uuid.UUID(response.headers["hx-redirect"].split("/")[2].split("?")[0])


def new_version(
    c: TestClient, doc_id: uuid.UUID, data: bytes, note: str = "", name: str = "notatka.txt"
) -> httpx.Response:
    # The CSRF token must be the first multipart field: send it as a field before the file.
    token = csrf(c, "/documents")  # the document page may be invisible to this user
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/versions",
        data={"csrf_token": token, "note": note},
        files={"file": (name, data, "application/octet-stream")},
        follow_redirects=False,
    )
    return response


def lifecycle(
    c: TestClient, doc_id: uuid.UUID, action: str, expected: str, version: uuid.UUID | None = None
) -> httpx.Response:
    data = {"action": action, "expected": expected, "csrf_token": csrf(c, "/documents")}
    if version is not None:
        data["version"] = str(version)
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/lifecycle", data=data, follow_redirects=False
    )
    return response


def document(app: FastAPI, doc_id: uuid.UUID) -> Document:
    db: Session
    with app.state.session_factory() as db:
        found = db.get(Document, doc_id)
        assert found is not None
        db.expunge(found)
        return found


def versions(app: FastAPI, doc_id: uuid.UUID) -> list[Version]:
    with app.state.session_factory() as db:
        rows = list(
            db.scalars(
                select(Version).where(Version.document_id == doc_id).order_by(Version.version_no)
            )
        )
        for row in rows:
            db.expunge(row)
        return rows


def process(rt: runtime.Runtime, version_id: uuid.UUID) -> None:
    assert pipeline.process(rt, version_id) == pipeline.Outcome.DONE


def refresh(rt: runtime.Runtime, doc_id: uuid.UUID) -> None:
    """What the actor search.refresh_document does in the worker."""
    with rt.session_factory.begin() as db:
        indexer.refresh_document(db, doc_id)


def indexed_versions(rt: runtime.Runtime, doc_id: uuid.UUID) -> set[uuid.UUID]:
    with rt.session_factory() as db:
        query = select(SearchDocument.version_id).where(SearchDocument.document_id == doc_id)
        return set(db.scalars(query))


def finds(c: TestClient, phrase: str, doc_id: uuid.UUID) -> bool:
    response = c.get("/search", params={"q": phrase})
    assert response.status_code == 200
    return f"/documents/{doc_id}" in response.text


def published_doc(
    clients: dict[str, TestClient], rt: runtime.Runtime, app: FastAPI, first: str
) -> tuple[uuid.UUID, uuid.UUID]:
    doc_id = upload(clients["owner"], text_file(first))
    v1 = versions(app, doc_id)[0].id
    process(rt, v1)
    assert lifecycle(clients["owner"], doc_id, "publish", "draft").status_code == 303
    return doc_id, v1


# --- the main flow -----------------------------------------------------------------------------


def test_new_version_waits_then_is_published_and_the_old_one_restored(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    old, new = word(), word()
    owner, reader = clients["owner"], clients["reader"]
    doc_id, v1 = published_doc(clients, rt, app, old)
    assert finds(reader, old, doc_id)

    response = new_version(owner, doc_id, text_file(new), note="poprawione dane")
    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"/documents/{doc_id}?done=version_uploaded"
    v2 = versions(app, doc_id)[1]
    assert (v2.version_no, v2.note) == (2, "poprawione dane")
    process(rt, v2.id)

    # Published stays version 1: readers find the old text only, the owner sees a hint.
    doc = document(app, doc_id)
    assert (doc.status, doc.published_version_id, doc.latest_version_id) == ("published", v1, v2.id)
    assert finds(reader, old, doc_id) and not finds(reader, new, doc_id)
    assert indexed_versions(rt, doc_id) == {v1, v2.id}  # latest and published
    assert "nowsza wersja czeka na publikację" in owner.get("/documents").text
    assert "nowsza wersja czeka" not in clients["other_publisher"].get("/documents").text
    page = reader.get(f"/documents/{doc_id}").text
    assert "Wersje</h2>" not in page and "poprawione dane" not in page
    assert '>1 <span class="muted">(opublikowana ' in page  # number and publication date
    assert "Wersje</h2>" in owner.get(f"/documents/{doc_id}").text

    # Publish version 2.
    response = lifecycle(owner, doc_id, "publish_version", "published", v2.id)
    assert response.status_code == 303, response.text
    assert app.state.events_seen[-1] == (
        DOCUMENT_PUBLISHED,
        {"document_id": str(doc_id), "version_id": str(v2.id)},
    )
    assert app.state.refreshes[-1] == str(doc_id)
    refresh(rt, doc_id)
    assert finds(reader, new, doc_id) and not finds(reader, old, doc_id)
    assert indexed_versions(rt, doc_id) == {v2.id}  # version 1 is neither latest nor published

    # Restore version 1: no new extraction, its text comes from ingestion.
    with rt.session_factory() as db:
        before = db.get(Result, v1)
        assert before is not None
        finished, attempts = before.finished_at, db.get(Version, v1).processing_attempts  # type: ignore[union-attr]
    response = lifecycle(owner, doc_id, "publish_version", "published", v1)
    assert response.status_code == 303
    refresh(rt, doc_id)
    assert finds(reader, old, doc_id) and not finds(reader, new, doc_id)
    assert indexed_versions(rt, doc_id) == {v1, v2.id}
    with rt.session_factory() as db:
        result = db.get(Result, v1)
        version = db.get(Version, v1)
        assert result is not None and version is not None
        assert (result.finished_at, version.processing_attempts) == (finished, attempts)

    with rt.session_factory() as db:
        entries = db.execute(
            select(AuditEntry.action, AuditEntry.details)
            .where(AuditEntry.entity_id == str(doc_id))
            .order_by(AuditEntry.id)
        ).all()
    actions = [a for a, _ in entries]
    assert actions == [
        "document.upload",
        "document.publish",
        "document.upload",
        "document.publish_version",
        "document.publish_version",
    ]
    assert entries[2][1]["version_no"] == 2
    assert entries[3][1]["version_id"] == str(v2.id)
    assert entries[3][1]["previous_version_id"] == str(v1)
    assert all("poprawione" not in str(d) and "notatka" not in str(d) for _, d in entries)
    with rt.session_factory() as db:  # the shared test database has other documents
        state = indexer.check(db)
    problems = {*state.missing, *state.different, *state.orphaned, *state.stale}
    assert not problems & {v1, v2.id}, state


def test_a_draft_publishes_a_chosen_version_and_drafts_search_the_latest(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    first, second = word(), word()
    owner, admin = clients["owner"], clients["admin"]
    doc_id = upload(owner, text_file(first))
    v1 = versions(app, doc_id)[0].id
    process(rt, v1)
    assert new_version(owner, doc_id, text_file(second)).status_code == 303
    v2 = versions(app, doc_id)[1].id
    process(rt, v2)
    # A draft searches its latest version; version 1 was pruned when version 2 was indexed.
    assert indexed_versions(rt, doc_id) == {v2}
    assert finds(admin, second, doc_id) and not finds(admin, first, doc_id)
    response = lifecycle(owner, doc_id, "publish", "draft", v1)
    assert response.status_code == 303
    refresh(rt, doc_id)
    assert document(app, doc_id).published_version_id == v1
    assert finds(clients["reader"], first, doc_id)
    # Already published: "publish_version" to the same version is refused as stale.
    assert lifecycle(owner, doc_id, "publish_version", "published", v1).status_code == 409
    # A version of another document is not accepted.
    other = upload(owner, text_file(word()))
    other_v = versions(app, other)[0].id
    assert lifecycle(owner, doc_id, "publish_version", "published", other_v).status_code == 404


# --- the index clean-up and its races --------------------------------------------------------


def test_a_superseded_version_extracted_late_is_not_indexed(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id, v1 = published_doc(clients, rt, app, word())
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    _, v2, v3 = (v.id for v in versions(app, doc_id))
    process(rt, v3)
    process(rt, v2)  # finished after version 3 was uploaded: never searched, so not indexed
    assert indexed_versions(rt, doc_id) == {v1, v3}
    with rt.session_factory() as db:
        assert (db.scalar(select(func.count()).where(Part.version_id == v2)) or 0) > 0  # text kept


def test_clean_up_never_removes_a_version_that_became_indexable_meanwhile(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id, v1 = published_doc(clients, rt, app, word())
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    v2 = versions(app, doc_id)[1].id
    process(rt, v2)
    assert lifecycle(owner, doc_id, "publish_version", "published", v2).status_code == 303
    # Leave the rows of version 1 behind, as if the refresh had not run yet: check() sees them
    # as orphaned (an older version).
    with rt.session_factory() as db:
        orphaned = indexer.check(db).orphaned
    assert v1 in orphaned
    # Meanwhile version 1 is published again and indexed (another request and the worker).
    assert lifecycle(owner, doc_id, "publish_version", "published", v1).status_code == 303
    refresh(rt, doc_id)
    # The clean-up decided on an old list: the DELETE re-checks, version 1 keeps its rows.
    indexer.remove_orphans(rt.session_factory, orphaned)
    assert v1 in indexed_versions(rt, doc_id)
    with rt.session_factory() as db:
        assert (db.scalar(select(func.count()).where(SearchPart.version_id == v1)) or 0) > 0


def test_clean_up_keeps_the_rows_while_the_latest_version_is_processed(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id, v1 = published_doc(clients, rt, app, word())
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    v2 = versions(app, doc_id)[1].id
    process(rt, v2)
    # Version 2 is processed again (worker busy with it) while the clean-up runs.
    old = datetime.now(UTC) - timedelta(hours=1)
    with rt.session_factory.begin() as db:
        assert processing.reset_for_reprocess(db, v2, stale_before=old)
        assert processing.claim(db, v2, stale_before=old) is not None
    with rt.session_factory.begin() as db:
        indexer.prune_document(db, doc_id)
    with rt.session_factory() as db:
        result = indexer.check(db)
    indexer.remove_orphans(rt.session_factory, result.orphaned)
    assert indexed_versions(rt, doc_id) == {v1, v2}


# --- permissions -------------------------------------------------------------------------------


def test_who_may_upload_a_new_version(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    doc_id, _ = published_doc(clients, rt, app, word())
    assert new_version(clients["reader"], doc_id, text_file(word())).status_code == 403
    assert new_version(clients["other_publisher"], doc_id, text_file(word())).status_code == 403
    assert new_version(clients["publish_any"], doc_id, text_file(word())).status_code == 403
    assert new_version(clients["edit_any"], doc_id, text_file(word())).status_code == 303
    assert new_version(clients["admin"], doc_id, text_file(word())).status_code == 303
    assert [v.version_no for v in versions(app, doc_id)] == [1, 2, 3]
    # A draft of the owner is not even visible to another publisher.
    draft = upload(clients["owner"], text_file(word()))
    assert new_version(clients["other_publisher"], draft, text_file(word())).status_code == 404
    # Archived: restore first.
    assert lifecycle(clients["owner"], draft, "archive", "draft").status_code == 303
    response = new_version(clients["owner"], draft, text_file(word()))
    assert response.status_code == 422
    assert "Najpierw go przywróć" in response.text


def test_who_may_publish_a_version(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    uploader = clients["uploader"]
    doc_id = upload(uploader, text_file(word()))
    v1 = versions(app, doc_id)[0].id
    with app.state.session_factory.begin() as db:  # published by someone allowed to
        found = db.get(Document, doc_id)
        assert found is not None
        found.status, found.published_version_id = "published", v1
    assert new_version(uploader, doc_id, text_file(word())).status_code == 303
    v2 = versions(app, doc_id)[1].id
    for name, status in (("uploader", 403), ("edit_any", 403), ("reader", 403)):
        response = lifecycle(clients[name], doc_id, "publish_version", "published", v2)
        assert response.status_code == status, name
    response = lifecycle(clients["publish_any"], doc_id, "publish_version", "published", v2)
    assert response.status_code == 303
    assert document(app, doc_id).published_version_id == v2


def test_readers_see_only_the_published_version(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, reader = clients["owner"], clients["reader"]
    doc_id, v1 = published_doc(clients, rt, app, word())
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    v2 = versions(app, doc_id)[1].id
    process(rt, v2)
    assert reader.get(f"/documents/{doc_id}/versions/{v2}/download").status_code == 404
    assert reader.get(f"/documents/{doc_id}/versions/{v1}/download").status_code == 200
    assert reader.get(f"/ingestion/versions/{v2}/parts").status_code == 404
    assert reader.get(f"/ingestion/versions/{v1}/parts").status_code == 200
    # The owner and holders of read_drafts see every version.
    for name in ("owner", "publish_any", "admin"):
        response = clients[name].get(f"/documents/{doc_id}/versions/{v2}/download")
        assert response.status_code == 200, name
    # Another publisher (documents.read only) is a reader of this document.
    other = clients["other_publisher"]
    assert other.get(f"/documents/{doc_id}/versions/{v2}/download").status_code == 404
    # A version id of another document is never served under this document.
    stranger = upload(owner, text_file(word()))
    stranger_v = versions(app, stranger)[0].id
    assert owner.get(f"/documents/{doc_id}/versions/{stranger_v}/download").status_code == 404
    with rt.session_factory() as db:
        entry = db.scalars(
            select(AuditEntry)
            .where(AuditEntry.action == "document.download", AuditEntry.entity_id == str(doc_id))
            .order_by(AuditEntry.id.desc())
        ).first()
        assert entry is not None and entry.details["version_no"] in (1, 2)


# --- identical files, concurrent uploads, OCR --------------------------------------------------


def test_identical_files(app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]) -> None:
    owner = clients["owner"]
    content = text_file(word())
    doc_id = upload(owner, content)
    response = new_version(owner, doc_id, content)
    assert response.status_code == 422
    assert "identyczny z wersją 1 tego dokumentu" in response.text
    assert len(versions(app, doc_id)) == 1
    # Identical to ANOTHER visible document: held for a decision, like a new document.
    other_content = text_file(word())
    other = upload(owner, other_content)
    response = new_version(owner, doc_id, other_content)
    assert response.status_code == 303
    batch_url = response.headers["location"]
    assert batch_url.startswith("/documents?batch=")
    assert len(versions(app, doc_id)) == 1
    page = owner.get(batch_url).text
    assert f"/documents/{other}" in page
    batch_id = batch_url.split("=", 1)[1]
    response = owner.post(
        f"/documents/upload/batches/{batch_id}/0",
        data={"decision": "keep", "csrf_token": csrf(owner, batch_url)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert [v.version_no for v in versions(app, doc_id)] == [1, 2]


def test_simultaneous_uploads_get_consecutive_numbers(
    app: FastAPI, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, text_file(word()))
    second = login(app, app.state.users["owner"])
    statuses: list[int] = []

    def send(c: TestClient) -> None:
        statuses.append(new_version(c, doc_id, text_file(word())).status_code)

    threads = [threading.Thread(target=send, args=(c,)) for c in (owner, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert statuses == [303, 303]
    assert [v.version_no for v in versions(app, doc_id)] == [1, 2, 3]
    assert document(app, doc_id).latest_version_id == versions(app, doc_id)[2].id


def test_waiting_ocr_of_a_superseded_version_is_stopped(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, text_file(word()))
    v1 = versions(app, doc_id)[0].id
    with app.state.session_factory.begin() as db:  # as if version 1 were a scan waiting for OCR
        version = db.get(Version, v1)
        assert version is not None
        version.processing_status, version.ocr_status = "needs_ocr", "queued"
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    with app.state.session_factory() as db:
        stopped = db.get(Version, v1)
        assert stopped is not None and stopped.ocr_status == "on_hold"
        candidates = {v for v, _ in processing.ocr_candidates(db)}
    assert v1 not in candidates  # `ocr --pending` never starts an older version


# --- title and description ---------------------------------------------------------------------


def edit(c: TestClient, doc_id: uuid.UUID, **fields: Any) -> httpx.Response:
    data = {"csrf_token": csrf(c, "/documents"), **fields}
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/metadata", data=data, follow_redirects=False
    )
    return response


def test_title_and_description(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, reader = clients["owner"], clients["reader"]
    doc_id, v1 = published_doc(clients, rt, app, word())
    title = f"Regulamin {word()}"
    response = edit(owner, doc_id, title=f"  {title}  ", description="Opis\nw dwóch liniach")
    assert response.headers["location"] == f"/documents/{doc_id}?done=metadata"
    doc = document(app, doc_id)
    assert (doc.title, doc.title_source) == (title, "user")
    assert doc.description == "Opis\nw dwóch liniach"
    assert doc.metadata_changed_at is not None
    assert app.state.events_seen[-1] == (DOCUMENT_METADATA_CHANGED, {"document_id": str(doc_id)})
    # Until the worker refreshes the document, the index row is stale.
    with rt.session_factory() as db:
        assert v1 in indexer.check(db).stale
    refresh(rt, doc_id)
    with rt.session_factory() as db:
        assert v1 not in indexer.check(db).stale
    assert finds(reader, title.split()[1], doc_id)
    # Nothing changed: no audit entry, no event.
    seen = len(app.state.events_seen)
    response = edit(owner, doc_id, title=title, description="Opis\nw dwóch liniach")
    assert response.headers["location"].endswith("done=metadata_unchanged")
    assert len(app.state.events_seen) == seen
    # Validation and permissions.
    assert edit(owner, doc_id, title="   ").status_code == 422
    assert edit(owner, doc_id, title="x" * 301).status_code == 422
    assert edit(reader, doc_id, title="Inny").status_code == 403
    assert edit(clients["other_publisher"], doc_id, title="Inny").status_code == 403
    response = edit(clients["edit_any"], doc_id, title=f"{title} 2", description=doc.description)
    assert response.status_code == 303
    with rt.session_factory() as db:
        changes = db.execute(
            select(AuditEntry.details)
            .where(
                AuditEntry.action == "document.metadata_change",
                AuditEntry.entity_id == str(doc_id),
            )
            .order_by(AuditEntry.id)
        ).all()
    assert [d for (d,) in changes] == [{"fields": ["title", "description"]}, {"fields": ["title"]}]


def test_worker_start_repairs_a_lost_refresh(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id, v1 = published_doc(clients, rt, app, word())
    assert new_version(owner, doc_id, text_file(word())).status_code == 303
    v2 = versions(app, doc_id)[1].id
    process(rt, v2)
    assert lifecycle(owner, doc_id, "publish_version", "published", v2).status_code == 303
    assert edit(owner, doc_id, title=f"Nowy {word()}").status_code == 303
    # The refresh message was lost: version 1 still indexed, version 2 has an old title.
    indexer.on_worker_start(rt)
    assert indexed_versions(rt, doc_id) == {v2}
    with rt.session_factory() as db:
        result = indexer.check(db)
    assert v2 not in result.stale and v1 not in result.orphaned
