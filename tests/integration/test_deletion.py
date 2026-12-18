"""Hard deletion of versions and documents, and the duplicate report (Phase 5 stage C, ADR-038).

Covers: what goes with a version or a document (file, extracted text, index rows, e-mail
headers, categories, waiting jobs) and what stays (the other versions, the audit trail);
the state rules (only version, published version, latest version, numbers never given again);
confirmation and reason; double clicks; races with the worker and with a publication; files
that cannot be removed and orphaned originals (storage-cleanup); permissions; the duplicate
report inside the viewer's visibility, "keep one, archive the others" and the search after it.
All data is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import random
import string
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select

from baza_wiedzy.cli import main
from baza_wiedzy.core import runtime
from baza_wiedzy.core.audit.service import Actor
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.db.models import AuditEntry
from baza_wiedzy.core.events import DOCUMENT_VERSION_DELETED
from baza_wiedzy.core.permissions.service import CurrentUser, current_user
from baza_wiedzy.core.registry import load_registry
from baza_wiedzy.main import create_app
from baza_wiedzy.modules.documents import categories, deletion, lifecycle
from baza_wiedzy.modules.documents.models import (
    Document,
    DocumentCategory,
    FileDeletion,
    Version,
)
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.ingestion import pipeline
from baza_wiedzy.modules.ingestion import routes as ingestion_routes
from baza_wiedzy.modules.ingestion import tasks as ingestion_tasks
from baza_wiedzy.modules.ingestion.models import OutboxEntry, Part, Result
from baza_wiedzy.modules.search import indexer
from baza_wiedzy.modules.search import tasks as search_tasks
from baza_wiedzy.modules.search.models import SearchDocument, SearchPart
from web_helpers import csrf, login, make_user

pytestmark = pytest.mark.integration


def word() -> str:
    return "".join(random.choices(string.ascii_lowercase, k=12))


@pytest.fixture(scope="module")
def app(migrated: Settings) -> Iterator[FastAPI]:
    with pytest.MonkeyPatch.context() as patch:
        # routes.py binds `enqueue` when it is first imported; it is imported above, before
        # this patch, and patched here too, so no test after this module gets the stub.
        patch.setattr(ingestion_tasks, "enqueue", lambda *a, **k: None)
        patch.setattr(ingestion_routes, "enqueue", lambda *a, **k: None)
        patch.setattr(search_tasks.refresh_document, "send", lambda *a, **k: None)
        app = create_app(
            migrated.model_copy(update={"db_pool_size": 4, "db_max_overflow": 0}),
            setup_logging=False,
        )
        app.state.deleted_events = []
        app.state.events.subscribe(DOCUMENT_VERSION_DELETED, app.state.deleted_events.append)
        yield app
        app.state.engine.dispose()


@pytest.fixture(scope="module")
def rt(migrated: Settings) -> Iterator[runtime.Runtime]:
    worker_settings = migrated.model_copy(update={"db_pool_size": 2})
    current = runtime.build(worker_settings, load_registry(worker_settings.enabled_modules))
    runtime.install(current)
    yield current
    runtime.install(None)
    current.close()


@pytest.fixture(scope="module")
def clients(app: FastAPI) -> dict[str, TestClient]:
    users = {
        "owner": make_user(app, "publisher"),
        "other_publisher": make_user(app, "publisher"),
        "reader": make_user(app, "reader"),
        "admin": make_user(app, "admin"),
        "edit_any": make_user(
            app, custom_codes={"documents.read", "documents.read_drafts", "documents.edit_any"}
        ),
        # Sees drafts and archived documents but not published ones (no documents.read).
        "drafts_editor": make_user(
            app, custom_codes={"documents.read_drafts", "documents.edit_any"}
        ),
        # May delete, sees drafts and published documents, not archived ones.
        "deleter": make_user(
            app, custom_codes={"documents.read", "documents.read_drafts", "documents.delete"}
        ),
    }
    app.state.users = users
    return {name: login(app, user) for name, user in users.items()}


# --- helpers -----------------------------------------------------------------------------------


def upload(c: TestClient, data: bytes, name: str = "notatka.txt") -> uuid.UUID:
    response: httpx.Response = c.post(
        "/documents/upload",
        files={"file": (name, data, "application/octet-stream")},
        headers={"HX-Request": "true", "X-CSRF-Token": csrf(c, "/documents/upload")},
        follow_redirects=False,
    )
    assert response.status_code == 204, response.text
    target = response.headers["hx-redirect"]
    if "batch=" not in target:
        return uuid.UUID(target.split("/")[2].split("?")[0])
    # Held as a possible duplicate: "Wgraj mimo to".
    batch = target.split("batch=")[1].split("&")[0]
    decided = c.post(
        f"/documents/upload/batches/{batch}/0",
        data={"decision": "keep", "csrf_token": csrf(c, "/documents")},
        follow_redirects=False,
    )
    assert decided.status_code in (204, 303), decided.text
    sha = hashlib.sha256(data).hexdigest()
    with c.app.state.session_factory() as db:  # type: ignore[attr-defined]
        found: uuid.UUID = db.scalar(
            select(Version.document_id)
            .where(Version.sha256 == sha, Version.original_filename == name)
            .order_by(Version.uploaded_at.desc())
            .limit(1)
        )
    return found


def text(*words: str) -> bytes:
    return f"Notatka testowa {' '.join(words)} {uuid.uuid4().hex}.\n".encode()


def new_version(c: TestClient, doc_id: uuid.UUID, data: bytes) -> None:
    response = c.post(
        f"/documents/{doc_id}/versions",
        data={"csrf_token": csrf(c, "/documents"), "note": ""},
        files={"file": ("nowa.txt", data, "application/octet-stream")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def lifecycle_post(
    c: TestClient, doc_id: uuid.UUID, action: str, expected: str, version: uuid.UUID | None = None
) -> httpx.Response:
    data = {"action": action, "expected": expected, "csrf_token": csrf(c, "/documents")}
    if version is not None:
        data["version"] = str(version)
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/lifecycle", data=data, follow_redirects=False
    )
    return response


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


def document(app: FastAPI, doc_id: uuid.UUID) -> Document | None:
    with app.state.session_factory() as db:
        found: Document | None = db.get(Document, doc_id)
        if found is not None:
            db.expunge(found)
        return found


def process(rt: runtime.Runtime, version_id: uuid.UUID) -> None:
    assert pipeline.process(rt, version_id) == pipeline.Outcome.DONE


def refresh(rt: runtime.Runtime, doc_id: uuid.UUID) -> None:
    with rt.session_factory.begin() as db:
        indexer.refresh_document(db, doc_id)


def published_with_two_versions(
    app: FastAPI, rt: runtime.Runtime, c: TestClient, first: str, second: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Version 1 published, version 2 (latest) waiting; both processed and indexed."""
    doc_id = upload(c, text(first))
    v1 = versions(app, doc_id)[0].id
    process(rt, v1)
    assert lifecycle_post(c, doc_id, "publish", "draft").status_code == 303
    new_version(c, doc_id, text(second))
    v2 = versions(app, doc_id)[1].id
    process(rt, v2)
    refresh(rt, doc_id)
    return doc_id, v1, v2


def file_of(app: FastAPI, version: Version) -> Path:
    return LocalStorage(app.state.settings.storage_dir).original_path(version.storage_key)


def delete_version_post(
    c: TestClient,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    confirm: str,
    reason: str = "erasure",
    **extra: str,
) -> httpx.Response:
    data = {"confirm": confirm, "reason": reason, "csrf_token": csrf(c, "/documents"), **extra}
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/versions/{version_id}/delete", data=data, follow_redirects=False
    )
    return response


def delete_document_post(
    c: TestClient, doc_id: uuid.UUID, confirm: str, reason: str = "erasure"
) -> httpx.Response:
    data = {"confirm": confirm, "reason": reason, "csrf_token": csrf(c, "/documents")}
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/delete", data=data, follow_redirects=False
    )
    return response


def audit(app: FastAPI, action: str, doc_id: uuid.UUID) -> list[dict[str, object]]:
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(AuditEntry.details)
            .where(AuditEntry.action == action, AuditEntry.entity_id == str(doc_id))
            .order_by(AuditEntry.id)
        )
        return [dict(d or {}) for d in rows]


def counts(app: FastAPI, version_id: uuid.UUID) -> dict[str, int]:
    with app.state.session_factory() as db:

        def n(model: type, column: Any) -> int:
            query = select(func.count()).select_from(model).where(column == version_id)
            return int(db.scalar(query) or 0)

        return {
            "parts": n(Part, Part.version_id),
            "results": n(Result, Result.version_id),
            "index_parts": n(SearchPart, SearchPart.version_id),
            "index_docs": n(SearchDocument, SearchDocument.version_id),
        }


def finds(c: TestClient, phrase: str, doc_id: uuid.UUID) -> bool:
    response = c.get("/search", params={"q": phrase})
    assert response.status_code == 200
    return f"/documents/{doc_id}" in response.text


# --- versions ----------------------------------------------------------------------------------


def test_delete_the_latest_waiting_version(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, admin, reader = clients["owner"], clients["admin"], clients["reader"]
    first, second = word(), word()
    doc_id, v1, v2 = published_with_two_versions(app, rt, owner, first, second)
    v2_row = versions(app, doc_id)[1]
    path = file_of(app, v2_row)
    assert path.exists() and counts(app, v2)["parts"] > 0 and counts(app, v2)["index_docs"] == 1
    # Searched is the published version 1; version 2 is indexed as the latest (ADR-036).
    assert finds(admin, first, doc_id) and not finds(admin, second, doc_id)

    page = admin.get(f"/documents/{doc_id}/versions/{v2}/delete")
    assert page.status_code == 200 and "wpisz numer wersji (2)" in page.text
    # Wrong confirmation and a missing reason change nothing.
    assert delete_version_post(admin, doc_id, v2, "1").status_code == 422
    assert delete_version_post(admin, doc_id, v2, "2", reason="").status_code == 422
    assert path.exists()

    response = delete_version_post(admin, doc_id, v2, " 2 ", reason="erasure")
    assert response.status_code == 303
    assert response.headers["location"] == f"/documents/{doc_id}?done=version_deleted"
    doc = document(app, doc_id)
    assert doc is not None
    assert (doc.latest_version_id, doc.published_version_id, doc.status) == (v1, v1, "published")
    assert doc.last_version_no == 2
    assert [v.id for v in versions(app, doc_id)] == [v1]
    assert not path.exists()
    assert counts(app, v2) == {"parts": 0, "results": 0, "index_parts": 0, "index_docs": 0}
    with app.state.session_factory() as db:
        assert db.get(FileDeletion, v2_row.storage_key) is None
    assert app.state.deleted_events[-1] == {"document_id": str(doc_id), "version_id": str(v2)}
    refresh(rt, doc_id)
    assert finds(reader, first, doc_id) and not finds(admin, second, doc_id)
    assert admin.get(f"/documents/{doc_id}/versions/{v2}/download").status_code == 404

    entries = audit(app, "document.version_delete", doc_id)
    assert entries == [
        {
            "version_id": str(v2),
            "version_no": 2,
            "reason": "erasure",
            "files": 1,
            "latest_version_id": str(v1),
            "published_version_id": str(v1),
        }
    ]
    # Numbers are never given again: the next upload is version 3.
    new_version(owner, doc_id, text(word()))
    assert [v.version_no for v in versions(app, doc_id)] == [1, 3]


def test_published_version_needs_another_one_or_unpublishing(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, admin, reader = clients["owner"], clients["admin"], clients["reader"]
    first, second = word(), word()
    doc_id, v1, v2 = published_with_two_versions(app, rt, owner, first, second)

    refused = delete_version_post(admin, doc_id, v1, "1")
    assert refused.status_code == 422 and "cofnij publikację" in refused.text
    assert "Opublikuj w jej miejsce" in admin.get(f"/documents/{doc_id}/versions/{v1}/delete").text
    # publish_instead must be another version of this document.
    other = delete_version_post(admin, doc_id, v1, "1", publish_instead=str(uuid.uuid4()))
    assert other.status_code == 422

    response = delete_version_post(admin, doc_id, v1, "1", publish_instead=str(v2))
    assert response.status_code == 303
    doc = document(app, doc_id)
    assert doc is not None and (doc.published_version_id, doc.latest_version_id) == (v2, v2)
    switched = audit(app, "document.publish_version", doc_id)[-1]
    assert switched["version_id"] == str(v2) and switched["source"] == "version_delete"
    refresh(rt, doc_id)
    assert finds(reader, second, doc_id) and not finds(reader, first, doc_id)

    # After unpublishing, a version can go without a replacement.
    new_version(owner, doc_id, text(word()))
    v3 = versions(app, doc_id)[-1].id
    assert lifecycle_post(owner, doc_id, "unpublish", "published").status_code == 303
    assert delete_version_post(admin, doc_id, v2, "2").status_code == 303
    doc = document(app, doc_id)
    assert doc is not None and (doc.status, doc.latest_version_id) == ("draft", v3)


def test_only_version_and_whole_document(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, admin = clients["owner"], clients["admin"]
    secret_title = f"Tajny tytuł {word()}"
    doc_id = upload(owner, text(word()), name="umowa-poufna.txt")
    v1 = versions(app, doc_id)[0]
    process(rt, v1.id)
    with app.state.session_factory.begin() as db:
        cid = categories.create(db, Actor(None, "test"), f"Kat {word()}", ip=None).id
        db.add(DocumentCategory(document_id=doc_id, category_id=cid))
        db.get(Document, doc_id).title = secret_title
    refused = delete_version_post(admin, doc_id, v1.id, "1")
    assert refused.status_code == 422 and "To jedyna wersja dokumentu" in refused.text
    page = admin.get(f"/documents/{doc_id}/delete")
    short = deletion.short_id(doc_id)
    assert page.status_code == 200 and short in page.text
    assert delete_document_post(admin, doc_id, "zle").status_code == 422
    assert document(app, doc_id) is not None

    response = delete_document_post(admin, doc_id, short.upper(), reason="duplicate")
    assert response.status_code == 303 and response.headers["location"] == "/documents?done=deleted"
    assert document(app, doc_id) is None and versions(app, doc_id) == []
    assert not file_of(app, v1).exists()
    assert counts(app, v1.id) == {"parts": 0, "results": 0, "index_parts": 0, "index_docs": 0}
    with app.state.session_factory() as db:
        assert (
            db.scalar(select(DocumentCategory).where(DocumentCategory.document_id == doc_id))
            is None
        )
        assert db.get(FileDeletion, v1.storage_key) is None
    entries = audit(app, "document.delete", doc_id)
    assert entries == [
        {
            "version_ids": [str(v1.id)],
            "version_nos": [1],
            "status": "draft",
            "reason": "duplicate",
            "files": 1,
        }
    ]
    with app.state.session_factory() as db:
        every = json.dumps(
            list(db.scalars(select(AuditEntry.details).where(AuditEntry.entity_id == str(doc_id))))
        )
    assert secret_title not in every and "umowa-poufna" not in every
    # The audit trail stays; the document page and the download are gone.
    assert admin.get(f"/documents/{doc_id}").status_code == 404
    assert admin.get(f"/documents/{doc_id}/download").status_code == 404


def test_double_click_is_harmless(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, admin = clients["owner"], clients["admin"]
    doc_id, _v1, v2 = published_with_two_versions(app, rt, owner, word(), word())
    first = delete_version_post(admin, doc_id, v2, "2")
    second = delete_version_post(admin, doc_id, v2, "2")
    assert first.status_code == second.status_code == 303
    assert second.headers["location"] == f"/documents/{doc_id}?done=version_gone"
    assert len(audit(app, "document.version_delete", doc_id)) == 1

    short = deletion.short_id(doc_id)
    assert delete_document_post(admin, doc_id, short).status_code == 303
    again = delete_document_post(admin, doc_id, short)
    assert again.status_code == 303 and again.headers["location"] == "/documents?done=gone"
    assert len(audit(app, "document.delete", doc_id)) == 1
    # A random ID answers the same as a deleted one.
    random_id = delete_document_post(admin, uuid.uuid4(), "x")
    assert random_id.headers["location"] == "/documents?done=gone"


# --- permissions -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "allowed"),
    [
        ("reader", False),
        ("owner", False),  # a Publisher cannot delete permanently, not even own documents
        ("other_publisher", False),
        ("edit_any", False),
        ("admin", True),
        ("deleter", True),
    ],
)
def test_who_deletes(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient], who: str, allowed: bool
) -> None:
    owner, c = clients["owner"], clients[who]
    doc_id, _v1, v2 = published_with_two_versions(app, rt, owner, word(), word())
    expected_get = 200 if allowed else 403
    assert c.get(f"/documents/{doc_id}/versions/{v2}/delete").status_code == expected_get
    assert c.get(f"/documents/{doc_id}/delete").status_code == expected_get
    detail = c.get(f"/documents/{doc_id}").text
    assert ("/delete" in detail) is allowed
    assert delete_version_post(c, doc_id, v2, "2").status_code == (303 if allowed else 403)
    assert (len(versions(app, doc_id)) == 1) is allowed
    short = deletion.short_id(doc_id)
    assert delete_document_post(c, doc_id, short).status_code == (303 if allowed else 403)
    assert (document(app, doc_id) is None) is allowed


def test_a_document_the_deleter_cannot_see_stays(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, deleter = clients["owner"], clients["deleter"]
    doc_id = upload(owner, text(word()))
    process(rt, versions(app, doc_id)[0].id)
    assert lifecycle_post(owner, doc_id, "archive", "draft").status_code == 303
    # Archived: invisible for this role. Same answer as for a deleted document; nothing goes.
    assert deleter.get(f"/documents/{doc_id}/delete").status_code == 404
    response = delete_document_post(deleter, doc_id, deletion.short_id(doc_id))
    assert response.headers["location"] == "/documents?done=gone"
    assert document(app, doc_id) is not None


# --- races -------------------------------------------------------------------------------------


def as_user(app: FastAPI, db: object, name: str) -> CurrentUser:
    from baza_wiedzy.core.db.models import User

    user = db.get(User, app.state.users[name].id)  # type: ignore[attr-defined]
    return current_user(db, user, app.state.permission_catalog)  # type: ignore[arg-type]


def _delete_now(app: FastAPI, doc_id: uuid.UUID, version_id: uuid.UUID, number: int) -> None:
    with app.state.session_factory() as db:
        user = as_user(app, db, "admin")
        result = deletion.delete_version(
            db, user, doc_id, version_id, confirm=str(number), reason="erasure", ip=None
        )
        db.commit()
        deletion.purge(db, LocalStorage(app.state.settings.storage_dir), result.storage_keys)


def test_worker_drops_a_version_deleted_during_extraction(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = clients["owner"]
    doc_id, _v1, _v2 = published_with_two_versions(app, rt, owner, word(), word())
    new_version(owner, doc_id, text(word()))
    v3 = versions(app, doc_id)[-1]
    real_extract = pipeline.extract

    def extract_then_delete(*args: object, **kwargs: object) -> object:
        collector = real_extract(*args, **kwargs)  # type: ignore[arg-type]
        _delete_now(app, doc_id, v3.id, v3.version_no)
        return collector

    monkeypatch.setattr(pipeline, "extract", extract_then_delete)
    assert pipeline.process(rt, v3.id) == pipeline.Outcome.SKIPPED
    assert counts(app, v3.id)["parts"] == 0
    with app.state.session_factory() as db:
        outbox = db.scalars(select(OutboxEntry.payload)).all()
    assert all(p.get("version_id") != str(v3.id) for p in outbox)
    assert versions(app, doc_id)[-1].version_no == 2  # nothing came back


def test_worker_drops_a_version_whose_file_is_gone(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = clients["owner"]
    doc_id, _v1, _v2 = published_with_two_versions(app, rt, owner, word(), word())
    new_version(owner, doc_id, text(word()))
    v3 = versions(app, doc_id)[-1]
    real_extract = pipeline.extract

    def delete_then_extract(*args: object, **kwargs: object) -> object:
        _delete_now(app, doc_id, v3.id, v3.version_no)  # the file is removed before reading
        return real_extract(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline, "extract", delete_then_extract)
    with caplog.at_level("INFO", logger="baza_wiedzy.modules.ingestion.pipeline"):
        assert pipeline.process(rt, v3.id) == pipeline.Outcome.SKIPPED
    assert "version deleted meanwhile" in caplog.text and "unexpected error" not in caplog.text
    # A queued message for the deleted version does nothing.
    assert pipeline.process(rt, v3.id) == pipeline.Outcome.SKIPPED


def test_waiting_ocr_of_a_deleted_version_is_gone(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    from baza_wiedzy.modules.documents import processing

    owner, admin = clients["owner"], clients["admin"]
    doc_id, _v1, v2 = published_with_two_versions(app, rt, owner, word(), word())
    with app.state.session_factory.begin() as db:
        version = db.get(Version, v2)
        assert version is not None
        version.processing_status, version.ocr_status, version.ocr_pages = "needs_ocr", "on_hold", 3
    with app.state.session_factory() as db:
        assert v2 in {v for v, _ in processing.ocr_candidates(db)}
    assert delete_version_post(admin, doc_id, v2, "2").status_code == 303
    with app.state.session_factory() as db:
        assert v2 not in {v for v, _ in processing.ocr_candidates(db)}
    # The search refresh of the document still works (no rows of the version left).
    refresh(rt, doc_id)
    assert counts(app, v2)["index_docs"] == 0


def test_publication_waits_for_the_deletion_and_sees_its_result(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id, v1, v2 = published_with_two_versions(app, rt, owner, word(), word())
    outcome: dict[str, object] = {}

    def publish_v2() -> None:
        with app.state.session_factory() as db:
            user = as_user(app, db, "owner")
            try:
                lifecycle.apply(
                    db, user, doc_id, lifecycle.PUBLISH_VERSION, expected_status="published",
                    ip=None, version_id=v2,
                )  # fmt: skip
                db.commit()
                outcome["result"] = "published"
            except lifecycle.LifecycleError as exc:
                db.rollback()
                outcome["result"] = type(exc).__name__

    with app.state.session_factory() as db:
        admin = as_user(app, db, "admin")
        deletion.delete_version(db, admin, doc_id, v2, confirm="2", reason="erasure", ip=None)
        thread = threading.Thread(target=publish_v2)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive()  # waits for the lock of the document
        db.commit()
    thread.join(10)
    assert outcome["result"] == "NotVisible"  # the version no longer exists
    doc = document(app, doc_id)
    assert doc is not None and (doc.published_version_id, doc.latest_version_id) == (v1, v1)


# --- files ------------------------------------------------------------------------------------


def test_a_file_that_cannot_be_removed_is_retried_by_storage_cleanup(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    owner, admin = clients["owner"], clients["admin"]
    doc_id, _v1, v2 = published_with_two_versions(app, rt, owner, word(), word())
    v2_row = versions(app, doc_id)[1]
    path = file_of(app, v2_row)

    def refuse(self: LocalStorage, key: str) -> int:
        raise PermissionError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(LocalStorage, "remove", refuse)
        assert delete_version_post(admin, doc_id, v2, "2").status_code == 303
    assert path.exists() and versions(app, doc_id)[-1].version_no == 1
    with app.state.session_factory() as db:
        row = db.get(FileDeletion, v2_row.storage_key)
        assert row is not None and (row.attempts, row.last_error) == (1, "PermissionError")

    for name, value in (
        ("DATABASE_URL", migrated.database_url),
        ("REDIS_URL", migrated.redis_url),
        ("SECRET_KEY", migrated.secret_key),
        ("STORAGE_DIR", app.state.settings.storage_dir),
    ):
        monkeypatch.setenv(name, value)
    capsys.readouterr()
    main(["storage-cleanup"])
    out = capsys.readouterr().out
    assert "Files of deleted versions removed:" in out
    assert not path.exists()
    with app.state.session_factory() as db:
        assert db.get(FileDeletion, v2_row.storage_key) is None


def test_storage_cleanup_dry_run_after_a_restore(
    app: FastAPI,
    clients: dict[str, TestClient],
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """restore.sh (ADR-041): report only; a version without its original file is the brake."""
    owner = clients["owner"]
    doc_id = upload(owner, text(word()))
    version = versions(app, doc_id)[0]
    path = file_of(app, version)
    storage = LocalStorage(app.state.settings.storage_dir)
    with app.state.session_factory() as db:
        missing, looked_at = deletion.missing_originals(db, storage)
    assert version.id not in missing and looked_at >= 1
    gone = path.read_bytes()
    path.unlink()
    leftover = uuid.uuid4().hex
    with app.state.session_factory.begin() as db:
        db.add(FileDeletion(storage_key=leftover))
    try:
        with app.state.session_factory() as db:
            missing, _ = deletion.missing_originals(db, storage)
            assert version.id in missing and deletion.pending_file_deletions(db) >= 1
        for name, value in (
            ("DATABASE_URL", migrated.database_url),
            ("REDIS_URL", migrated.redis_url),
            ("SECRET_KEY", migrated.secret_key),
            ("STORAGE_DIR", app.state.settings.storage_dir),
        ):
            monkeypatch.setenv(name, value)
        capsys.readouterr()
        assert main(["storage-cleanup", "--dry-run"]) == 1
        out = capsys.readouterr().out
        assert "nothing is removed" in out and str(version.id) in out
        assert "Versions without their original file: " in out
        with app.state.session_factory() as db:  # nothing done
            assert db.get(FileDeletion, leftover) is not None
    finally:
        path.write_bytes(gone)
        with app.state.session_factory.begin() as db:
            db.execute(sa_delete(FileDeletion).where(FileDeletion.storage_key == leftover))


def test_storage_cleanup_removes_unreferenced_originals_with_a_brake(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, text(word()))
    referenced = versions(app, doc_id)[0]
    storage = LocalStorage(tmp_path)
    old = time.time() - 3 * 3600

    def place(key: str) -> Path:
        path = storage.original_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        import os

        os.utime(path, (old, old))
        return path

    kept = place(referenced.storage_key)
    orphan = place(uuid.uuid4().hex)
    fresh = storage.original_path(uuid.uuid4().hex)  # new: may belong to an upload in progress
    fresh.parent.mkdir(parents=True, exist_ok=True)
    fresh.write_bytes(b"x")
    for name, value in (
        ("DATABASE_URL", migrated.database_url),
        ("REDIS_URL", migrated.redis_url),
        ("SECRET_KEY", migrated.secret_key),
        ("STORAGE_DIR", str(tmp_path)),
    ):
        monkeypatch.setenv(name, value)
    # Pending deletions of the real storage are not this directory's business.
    monkeypatch.setattr(deletion, "purge_pending", lambda db, storage: (0, 0))
    capsys.readouterr()
    # Default 24 hours: an original of three hours is not touched (an upload whose
    # transaction has not committed yet is always younger than that).
    assert main(["storage-cleanup"]) == 0
    assert "no version refers to: 0 of 0; removed 0" in capsys.readouterr().out
    assert orphan.exists()
    assert main(["storage-cleanup", "--orphans-older-than", "0.5"]) == 2
    assert "at least 1 hour" in capsys.readouterr().out and orphan.exists()
    two = ["storage-cleanup", "--orphans-older-than", "2"]
    assert main(two) == 0
    assert "no version refers to: 1 of 2; removed 1" in capsys.readouterr().out
    assert kept.exists() and not orphan.exists() and fresh.exists()

    many = [place(uuid.uuid4().hex) for _ in range(12)]
    assert main(two) == 1
    assert "NOT removed" in capsys.readouterr().out and all(p.exists() for p in many)
    assert main([*two, "--remove-many-orphans"]) == 0
    assert not any(p.exists() for p in many) and kept.exists()


# --- duplicate report --------------------------------------------------------------------------


def test_duplicate_report_archive_and_search(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, other, admin, reader = (
        clients["owner"], clients["other_publisher"], clients["admin"], clients["reader"]
    )  # fmt: skip
    marker = word()
    content = text(marker)
    a = upload(owner, content, name="a.txt")
    b = upload(other, content, name="b.txt")
    c = upload(owner, content, name="c.txt")
    for d in (a, b, c):
        process(rt, versions(app, d)[0].id)
    assert lifecycle_post(owner, a, "publish", "draft").status_code == 303
    assert lifecycle_post(owner, c, "publish", "draft").status_code == 303
    for d in (a, c):
        refresh(rt, d)
    assert finds(reader, marker, a) and finds(reader, marker, c)

    page = admin.get("/admin/duplicates").text
    sha = versions(app, a)[0].sha256
    assert f'value="{sha}"' in page
    for d in (a, b, c):
        assert f"/documents/{d}/delete?reason=duplicate" in page
    # Suggested to keep: the oldest published document.
    assert f'name="keep" value="{a}" aria-label="Zostaw" required checked' in page

    # Archive all but a; the page must list exactly what it showed.
    token = csrf(admin, "/admin/duplicates")
    shown = [f"{a}:published", f"{b}:draft", f"{c}:published"]
    stale = admin.post(
        "/admin/duplicates/archive",
        data={"sha256": sha, "keep": str(a), "member": shown[:2], "csrf_token": token},
    )
    assert stale.status_code == 409
    response = admin.post(
        "/admin/duplicates/archive",
        data={"sha256": sha, "keep": str(a), "member": shown, "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303 and "done=archived&n=2" in response.headers["location"]
    for d in (b, c):
        doc = document(app, d)
        assert doc is not None and doc.status == "archived"
        assert audit(app, "document.archive", d)[-1]["to"] == "archived"
    refresh(rt, c)
    assert finds(reader, marker, a) and not finds(reader, marker, c)
    assert f'value="{sha}"' not in admin.get("/admin/duplicates").text
    assert f'value="{sha}"' in admin.get("/admin/duplicates", params={"archived": "1"}).text
    # Archiving is reversible (Phase 3): "Przywróć" makes a draft again.
    assert lifecycle_post(admin, c, "restore", "archived").status_code == 303
    restored = document(app, c)
    assert restored is not None and restored.status == "draft"


def test_duplicate_report_shows_only_what_the_viewer_can_see(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, drafts_editor = clients["owner"], clients["drafts_editor"]
    content = text(word())
    published = upload(owner, content, name="p.txt")
    draft = upload(owner, content, name="d.txt")
    for d in (published, draft):
        process(rt, versions(app, d)[0].id)
    assert lifecycle_post(owner, published, "publish", "draft").status_code == 303
    sha = versions(app, draft)[0].sha256
    # This role sees drafts but not published documents: one visible member, no group.
    page = drafts_editor.get("/admin/duplicates").text
    assert f'value="{sha}"' not in page and str(published) not in page
    assert clients["admin"].get("/admin/duplicates").text.count(sha) >= 1


@pytest.mark.parametrize(
    ("who", "status"),
    [("reader", 403), ("owner", 403), ("edit_any", 200), ("admin", 200), ("deleter", 403)],
)
def test_who_sees_the_duplicate_report(
    clients: dict[str, TestClient], who: str, status: int
) -> None:
    c = clients[who]
    assert c.get("/admin/duplicates").status_code == status
    response = c.post(
        "/admin/duplicates/archive",
        data={"sha256": "0" * 64, "keep": str(uuid.uuid4()), "csrf_token": csrf(c, "/search")},
    )
    assert response.status_code == (409 if status == 200 else 403)
