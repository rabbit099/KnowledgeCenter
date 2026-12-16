"""Page previews of PDF versions (Phase 5 stage D, ADR-039): automatic request after upload, the
worker job (ready, failed, skipped, deleted meanwhile), who may open which page (the same rule as
the download), headers, one audit entry per opening, deletion of the files with the version,
`previews --missing`, the worker start and storage-cleanup. Synthetic PDFs only."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from baza_wiedzy.cli import main
from baza_wiedzy.core import runtime
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.db.models import AuditEntry
from baza_wiedzy.core.registry import load_registry
from baza_wiedzy.main import create_app
from baza_wiedzy.modules.documents.models import Version
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.ingestion import preview, sandbox, startup
from baza_wiedzy.modules.ingestion import tasks as ingestion_tasks
from baza_wiedzy.modules.ingestion.pipeline import Outcome
from baza_wiedzy.modules.search import tasks as search_tasks
from fixtures import samples
from web_helpers import client, csrf, login, make_user

pytestmark = pytest.mark.integration

SENT: list[str] = []


@pytest.fixture(scope="module")
def app(migrated: Settings) -> Iterator[FastAPI]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ingestion_tasks, "enqueue", lambda *a, **k: None)
        patch.setattr(ingestion_tasks, "enqueue_preview", lambda v, s: SENT.append(str(v)))
        patch.setattr(search_tasks.refresh_document, "send", lambda *a, **k: None)
        app = create_app(
            migrated.model_copy(update={"db_pool_size": 4, "db_max_overflow": 0}),
            setup_logging=False,
        )
        yield app
        app.state.engine.dispose()


@pytest.fixture(scope="module")
def rt(migrated: Settings) -> Iterator[runtime.Runtime]:
    worker_settings = migrated.model_copy(update={"db_pool_size": 2, "preview_max_pages": 3})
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
    }
    app.state.users = users
    return {name: login(app, user) for name, user in users.items()}


def upload(c: TestClient, data: bytes, name: str = "plik.pdf") -> uuid.UUID:
    response: httpx.Response = c.post(
        "/documents/upload",
        files={"file": (name, data, "application/octet-stream")},
        headers={"HX-Request": "true", "X-CSRF-Token": csrf(c, "/documents/upload")},
        follow_redirects=False,
    )
    assert response.status_code == 204, response.text
    return uuid.UUID(response.headers["hx-redirect"].split("/")[2].split("?")[0])


def new_version(c: TestClient, doc_id: uuid.UUID, data: bytes, name: str = "nowa.pdf") -> None:
    response = c.post(
        f"/documents/{doc_id}/versions",
        data={"csrf_token": csrf(c, "/documents"), "note": ""},
        files={"file": (name, data, "application/octet-stream")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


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


def pdf(*pages: str) -> bytes:
    return samples.text_pdf([f"{p} {uuid.uuid4().hex}" for p in (pages or ("Strona",))])


def previews_count(app: FastAPI, doc_id: uuid.UUID) -> int:
    with app.state.session_factory() as db:
        return len(
            list(
                db.scalars(
                    select(AuditEntry.id).where(
                        AuditEntry.action == "document.preview",
                        AuditEntry.entity_id == str(doc_id),
                    )
                )
            )
        )


def storage(app: FastAPI) -> LocalStorage:
    return LocalStorage(app.state.settings.storage_dir)


def lifecycle(c: TestClient, doc_id: uuid.UUID, action: str, expected: str) -> None:
    response = c.post(
        f"/documents/{doc_id}/lifecycle",
        data={"action": action, "expected": expected, "csrf_token": csrf(c, "/documents")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


# --- the job -------------------------------------------------------------------------------


def test_upload_asks_for_a_preview_and_the_worker_renders_it(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, pdf("Pierwsza", "Druga", "Trzecia", "Czwarta", "Piąta"), "pięć.pdf")
    v1 = versions(app, doc_id)[0]
    assert v1.preview_status == "pending" and str(v1.id) in SENT
    page = owner.get(f"/documents/{doc_id}").text
    assert "Podgląd jest przygotowywany" in page

    assert preview.render(rt, v1.id) == Outcome.DONE
    v1 = versions(app, doc_id)[0]
    assert (v1.preview_status, v1.preview_pages, v1.preview_truncated) == ("ready", 3, True)
    directory = storage(app).derived_dir(v1.storage_key)
    assert sorted(p.name for p in directory.iterdir()) == [
        "page-0001.webp",
        "page-0002.webp",
        "page-0003.webp",
    ]
    # A second message for the same version does nothing.
    assert preview.render(rt, v1.id) == Outcome.SKIPPED

    base = f"/documents/{doc_id}/versions/{v1.id}/preview"
    assert f'href="{base}"' in owner.get(f"/documents/{doc_id}").text
    opened = owner.get(base)
    assert opened.status_code == 200 and opened.headers["cache-control"] == "private, no-store"
    assert "Strona 1 z 3" in opened.text and "tylko pierwsze 3 stron" in opened.text
    assert f'src="{base}/1"' in opened.text and f'href="{base}?page=2"' in opened.text
    assert previews_count(app, doc_id) == 1
    second = owner.get(base, params={"page": "2"})
    assert "Strona 2 z 3" in second.text and previews_count(app, doc_id) == 1  # not per page

    image = owner.get(f"{base}/2")
    assert image.status_code == 200 and image.content[:4] == b"RIFF"
    assert image.headers["content-type"] == "image/webp"
    assert image.headers["cache-control"] == "private, no-store"
    assert image.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in image.headers["content-security-policy"]
    assert owner.get(f"{base}/4").status_code == 404
    assert owner.get(f"{base}/0").status_code == 404
    with app.state.session_factory() as db:
        details = db.scalars(
            select(AuditEntry.details).where(
                AuditEntry.action == "document.preview", AuditEntry.entity_id == str(doc_id)
            )
        ).one()
    assert details == {"version_id": str(v1.id), "version_no": 1}
    assert "pięć" not in json.dumps(details)


def test_other_formats_get_no_preview(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, f"Notatka {uuid.uuid4().hex}".encode(), "notatka.txt")
    version = versions(app, doc_id)[0]
    assert version.preview_status is None
    assert preview.render(rt, version.id) == Outcome.SKIPPED
    assert owner.get(f"/documents/{doc_id}/versions/{version.id}/preview").status_code == 404
    assert "Podgląd" not in owner.get(f"/documents/{doc_id}").text


@pytest.mark.parametrize(
    ("data", "status", "message"),
    [
        (samples.encrypted_pdf, "skipped", "chroniony hasłem"),
        (lambda: samples.text_pdf()[:400] + b"\n%%EOF\n", "failed", "uszkodzony"),
    ],
)
def test_protected_and_damaged_files(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    data: object,
    status: str,
    message: str,
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, data(), "zly.pdf")  # type: ignore[operator]
    version = versions(app, doc_id)[0]
    assert preview.render(rt, version.id) == Outcome.FAILED
    version = versions(app, doc_id)[0]
    assert version.preview_status == status
    page = owner.get(f"/documents/{doc_id}/versions/{version.id}/preview")
    assert "Podgląd niedostępny" in page.text and message in page.text
    assert owner.get(f"/documents/{doc_id}/versions/{version.id}/preview/1").status_code == 404
    assert not storage(app).derived_dir(version.storage_key).exists()


def test_time_limit_ends_as_failed(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, pdf("Wolny"), "wolny.pdf")
    version = versions(app, doc_id)[0]

    def too_slow(*args: object, **kwargs: object) -> object:
        raise sandbox.IsolationTimeout("timeout")

    monkeypatch.setattr(sandbox, "run", too_slow)
    assert preview.render(rt, version.id) == Outcome.FAILED
    version = versions(app, doc_id)[0]
    assert (
        version.preview_status == "failed"
        and "pamięci albo czasu"
        in owner.get(f"/documents/{doc_id}/versions/{version.id}/preview").text
    )


# --- who sees what -----------------------------------------------------------------------------


def test_preview_follows_the_download_rule(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, other, reader, admin = (
        clients["owner"], clients["other_publisher"], clients["reader"], clients["admin"]
    )  # fmt: skip
    doc_id = upload(owner, pdf("Szkic"), "szkic.pdf")
    v1 = versions(app, doc_id)[0]
    assert preview.render(rt, v1.id) == Outcome.DONE
    url = f"/documents/{doc_id}/versions/{v1.id}/preview"
    # A draft: owner and admin, nobody else (404, as for the download).
    for c, code in ((owner, 200), (admin, 200), (reader, 404), (other, 404)):
        assert c.get(url).status_code == code
        assert c.get(f"{url}/1").status_code == code
    lifecycle(owner, doc_id, "publish", "draft")
    new_version(owner, doc_id, pdf("Nowa"))
    v2 = versions(app, doc_id)[1]
    assert preview.render(rt, v2.id) == Outcome.DONE
    url2 = f"/documents/{doc_id}/versions/{v2.id}/preview"
    # Published version 1: readers see it; the waiting version 2 only the owner and admin.
    for c, first, second in (
        (reader, 200, 404),
        (other, 200, 404),
        (owner, 200, 200),
        (admin, 200, 200),
    ):
        assert c.get(f"{url}/1").status_code == first
        assert c.get(f"{url2}/1").status_code == second
        assert c.get(url2).status_code == second
    # A version of another document under this document's ID: 404.
    foreign = upload(admin, pdf("Obcy"), "obcy.pdf")
    fv = versions(app, foreign)[0]
    assert admin.get(f"/documents/{doc_id}/versions/{fv.id}/preview").status_code == 404
    lifecycle(owner, doc_id, "archive", "published")
    assert reader.get(f"{url}/1").status_code == 404


def test_anonymous_gets_the_login_page(app: FastAPI, clients: dict[str, TestClient]) -> None:
    anonymous = client(app)
    doc_id, vid = uuid.uuid4(), uuid.uuid4()
    for path in (
        f"/documents/{doc_id}/versions/{vid}/preview",
        f"/documents/{doc_id}/versions/{vid}/preview/1",
    ):
        response = anonymous.get(path, follow_redirects=False)
        assert response.status_code in (303, 401) and "/login" in response.headers.get(
            "location", "/login"
        )


# --- deletion and races (stage C) ------------------------------------------------------------


def _delete_version(c: TestClient, doc_id: uuid.UUID, version_id: uuid.UUID, number: int) -> None:
    response = c.post(
        f"/documents/{doc_id}/versions/{version_id}/delete",
        data={"confirm": str(number), "reason": "erasure", "csrf_token": csrf(c, "/documents")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def test_deleting_a_version_removes_its_preview(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, admin = clients["owner"], clients["admin"]
    doc_id = upload(owner, pdf("Jeden"), "jeden.pdf")
    new_version(owner, doc_id, pdf("Dwa"))
    v1, v2 = versions(app, doc_id)
    for v in (v1, v2):
        assert preview.render(rt, v.id) == Outcome.DONE
    directory = storage(app).derived_dir(v2.storage_key)
    assert directory.is_dir()
    _delete_version(admin, doc_id, v2.id, 2)
    assert not directory.exists() and not storage(app).original_path(v2.storage_key).exists()
    assert storage(app).derived_dir(v1.storage_key).is_dir()
    response = admin.post(
        f"/documents/{doc_id}/delete",
        data={
            "confirm": doc_id.hex[:8],
            "reason": "erasure",
            "csrf_token": csrf(admin, "/documents"),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert not storage(app).derived_dir(v1.storage_key).exists()


def test_a_version_deleted_while_rendering_leaves_nothing(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, admin = clients["owner"], clients["admin"]
    doc_id = upload(owner, pdf("Jeden"), "jeden.pdf")
    new_version(owner, doc_id, pdf("Dwa"))
    v2 = versions(app, doc_id)[1]
    real_run = sandbox.run

    def render_then_delete(*args: object, **kwargs: object) -> object:
        finished = real_run(*args, **kwargs)  # type: ignore[arg-type]
        _delete_version(admin, doc_id, v2.id, 2)
        return finished

    monkeypatch.setattr(sandbox, "run", render_then_delete)
    assert preview.render(rt, v2.id) == Outcome.SKIPPED
    assert not storage(app).derived_dir(v2.storage_key).exists()
    leftovers = list((Path(app.state.settings.storage_dir) / ".work").glob("preview-*"))
    assert leftovers == []


def test_a_version_deleted_before_the_job_starts(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, admin = clients["owner"], clients["admin"]
    doc_id = upload(owner, pdf("Jeden"), "jeden.pdf")
    new_version(owner, doc_id, pdf("Dwa"))
    v2 = versions(app, doc_id)[1]
    _delete_version(admin, doc_id, v2.id, 2)
    assert preview.render(rt, v2.id) == Outcome.SKIPPED


# --- operations --------------------------------------------------------------------------------


def _cli_env(monkeypatch: pytest.MonkeyPatch, migrated: Settings, storage_dir: str) -> None:
    for name, value in (
        ("DATABASE_URL", migrated.database_url),
        ("REDIS_URL", migrated.redis_url),
        ("SECRET_KEY", migrated.secret_key),
        ("STORAGE_DIR", storage_dir),
    ):
        monkeypatch.setenv(name, value)


def test_previews_missing_and_the_worker_start(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    owner = clients["owner"]
    doc_id = upload(owner, pdf("Import"), "import.pdf")
    version = versions(app, doc_id)[0]
    with app.state.session_factory.begin() as db:  # as after an import with PREVIEW_AUTO=false
        row = db.get(Version, version.id)
        assert row is not None
        row.preview_status = None
    queued: list[str] = []
    monkeypatch.setattr(ingestion_tasks, "enqueue_preview", lambda v, s: queued.append(str(v)))
    _cli_env(monkeypatch, migrated, app.state.settings.storage_dir)
    assert main(["previews", "--missing"]) == 0
    assert str(version.id) in queued and "Queued for preview:" in capsys.readouterr().out
    assert versions(app, doc_id)[0].preview_status == "pending"
    assert main(["previews"]) == 1  # neither IDs nor --missing

    queued.clear()
    monkeypatch.setattr(startup, "enqueue_preview", lambda v, s: queued.append(str(v)))
    monkeypatch.setattr(startup, "enqueue", lambda *a, **k: None)
    monkeypatch.setattr(startup, "enqueue_ocr", lambda *a, **k: None)
    startup.recover(rt)
    assert str(version.id) in queued  # a lost message is sent again


def test_previews_missing_renders_again_previews_whose_files_are_gone(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After a restore: backups leave derived/ out (ADR-041) but the database says "ready"."""
    owner = clients["owner"]
    doc_id = upload(owner, pdf("Odtworzony"), "odtworzony.pdf")
    version = versions(app, doc_id)[0]
    assert preview.render(rt, version.id) == Outcome.DONE
    shutil.rmtree(storage(app).derived_dir(version.storage_key))
    base = f"/documents/{doc_id}/versions/{version.id}/preview"
    assert owner.get(f"{base}/1").status_code == 404  # the state alone is not enough

    queued: list[str] = []
    monkeypatch.setattr(ingestion_tasks, "enqueue_preview", lambda v, s: queued.append(str(v)))
    _cli_env(monkeypatch, migrated, app.state.settings.storage_dir)
    assert main(["previews", "--missing"]) == 0
    out = capsys.readouterr().out
    assert "files are missing: " in out and str(version.id) in queued
    assert versions(app, doc_id)[0].preview_status == "pending"
    assert preview.render(rt, version.id) == Outcome.DONE
    assert owner.get(f"{base}/1").status_code == 200


def test_storage_cleanup_removes_orphaned_previews(
    app: FastAPI,
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    local = LocalStorage(tmp_path)
    orphan = local.derived_dir(uuid.uuid4().hex)
    orphan.mkdir(parents=True)
    (orphan / "page-0001.webp").write_bytes(b"RIFF0000WEBP")
    old = time.time() - 30 * 3600
    os.utime(orphan, (old, old))
    _cli_env(monkeypatch, migrated, str(tmp_path))
    from baza_wiedzy.modules.documents import deletion

    monkeypatch.setattr(deletion, "purge_pending", lambda db, storage: (0, 0))
    assert main(["storage-cleanup"]) == 0
    assert "no version refers to: 1 of 1; removed 1" in capsys.readouterr().out
    assert not orphan.exists()
