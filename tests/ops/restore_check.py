"""`make restore-test` (scripts/restore_test.sh, ADR-041): seeds the SOURCE stack with synthetic
documents, records what the users see, and after backup.sh + restore.sh compares the TARGET
with it. Runs in the test image on the backend network of one stack, with its storage volume
at /data/storage, as the app user; the stack's own workers do the processing.

    restore_check.py seed       documents, versions, a deleted version, categories, a scan with
                                OCR, PDF previews, duplicates, three roles (workers running)
    restore_check.py inflight   with the workers stopped: an upload whose job is only in Redis,
                                a version "in processing", a title change whose index refresh
                                is only in Redis, a deletion row whose file comes back from tar
    restore_check.py snapshot   searches of three roles, versions, categories, previews, audit
    restore_check.py check      the same on the target, plus the reconciliation after restore
    restore_check.py compare    the same data and what the users see, without the restore part
                                (make update-test: after update.sh, rollback.sh, update.sh)

Synthetic data only (fixtures in tests/fixtures). State: /work/state.json.
"""

from __future__ import annotations

import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from baza_wiedzy.core import runtime
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.queue import setup_broker
from baza_wiedzy.core.registry import load_registry
from baza_wiedzy.main import create_app
from baza_wiedzy.modules.documents.models import Version
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.search import indexer
from fixtures import samples
from fixtures.scans import BASE_LINES, page_image, scan_pdf
from web_helpers import PASSWORD, client, csrf, login, make_user

STATE = Path("/work/state.json")
LINK = re.compile(r'href="/documents/([0-9a-f-]{36})"')
QUERIES = [
    "chłodniczych", "chlodniczych", "urządzenie", '"protokół odbioru"', "umowa -najmu",
    "600100123", "600 100 123", "biuro@example.com", "contracts", "wersjadruga",
    "Przegląd urządzeń", "tabela", "załącznik", "faktura", "duplikatowy", "klimatyzatory",
]  # fmt: skip
# Words of the documents changed while the workers were stopped (not in QUERIES: their result
# differs on purpose between the source and the restored target).
PENDING_WORD, PROCESSING_WORD, RENAMED_WORD = "zaleglyplik", "przerwanyplik", "tytulzmieniony"

settings = Settings()
broker = setup_broker(settings, load_registry(settings.enabled_modules))
app = create_app(settings, setup_logging=False)
rt = runtime.build(settings, load_registry(settings.enabled_modules))
storage = LocalStorage(settings.storage_dir)
failures: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("OK   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        failures.append(what)


def load() -> dict[str, Any]:
    return dict(json.loads(STATE.read_text()))


def save(state: dict[str, Any]) -> None:
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))


def sql(query: str, **params: Any) -> list[Any]:
    with rt.session_factory() as db:
        return list(db.execute(text(query), params).all())


def wait(what: str, condition: Any, seconds: int = 300) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            print(f"     {what}: done", flush=True)
            return
        time.sleep(2)
    raise SystemExit(f"timeout: {what}")


def all_processed() -> bool:
    rows = sql("SELECT processing_status, ocr_status FROM doc_versions")
    return all(p in ("done", "failed") and o not in ("queued", "running") for p, o in rows)


def previews_settled() -> bool:
    return not sql(
        "SELECT 1 FROM doc_versions WHERE kind = 'pdf' AND (preview_status IS NULL "
        "OR preview_status = 'pending')"
    )


def index_clean() -> bool:
    with rt.session_factory() as db:
        return bool(indexer.check(db).ok)


def upload(c: TestClient, name: str, data: bytes, *, held: str = "") -> str:
    """Document ID; a file held as a possible duplicate is kept ("Wgraj mimo to") unless
    held="leave": then the batch ID (the file stays in .batches/, which the backup holds)."""
    r = c.post(
        "/documents/upload",
        files={"file": (name, data, "application/octet-stream")},
        headers={"HX-Request": "true", "X-CSRF-Token": csrf(c, "/documents/upload")},
        follow_redirects=False,
    )
    assert r.status_code == 204, (r.status_code, r.text[:200])
    target = str(r.headers["hx-redirect"])
    if "batch=" not in target:
        return target.split("/")[2].split("?")[0]
    batch_id = target.split("batch=")[1]
    if held == "leave":
        return batch_id
    keep = c.post(
        f"/documents/upload/batches/{batch_id}/0",
        data={"csrf_token": csrf(c, target), "decision": "keep"},
        follow_redirects=False,
    )
    assert keep.status_code == 303, keep.status_code
    (doc,) = sql("SELECT id FROM doc_documents ORDER BY created_at DESC LIMIT 1")[0]
    return str(doc)


def post(c: TestClient, path: str, data: dict[str, Any], **kw: Any) -> None:
    r = c.post(
        path, data={"csrf_token": csrf(c, "/documents"), **data}, follow_redirects=False, **kw
    )
    assert r.status_code == 303, (path, r.status_code, r.text[:300])


def user_client(username: str) -> TestClient:
    c = client(app)
    r = c.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": csrf(c)},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.status_code
    return c


def results(c: TestClient, query: str) -> list[str]:
    seen: list[str] = []
    for doc in LINK.findall(c.get("/search", params={"q": query}).text):
        if doc not in seen:
            seen.append(doc)
    return seen


def seed() -> None:
    admin, publisher, reader = (make_user(app, r) for r in ("admin", "publisher", "reader"))
    pc, ac = login(app, publisher), login(app, admin)
    same = "Dokument duplikatowy: lista klimatyzatory do przeglądu.".encode()
    files = [
        ("protokol.txt", "Protokół odbioru urządzeń chłodniczych. Kontakt 600 100 123, "
         "biuro@example.com. Przegląd urządzeń.".encode()),
        ("umowa.txt", "Umowa najmu lokalu użytkowego, faktura za październik.".encode("cp1250")),
        ("raport.pdf", samples.text_pdf(["Raport kwartalny: contracts and invoices",
                                         "Druga strona raportu, załącznik 2"])),
        ("tabela.docx", samples.docx_bytes(["Zestawienie urządzeń"],
                                           table=[["Pozycja", "Ilość"], ["Tabela pomp", "4"]])),
        ("poczta.eml", samples.eml_bytes(attachments=[
            ("faktura.pdf", samples.text_pdf(["Faktura VAT nr 14/2026"]), "application/pdf")])),
        ("skan.pdf", scan_pdf(page_image([*BASE_LINES, "Kod KLM-7"]))),
        ("kopia1.txt", same),
        ("kopia2.txt", same),
    ]  # fmt: skip
    docs = {name: upload(pc, name, data) for name, data in files}
    batch = upload(pc, "kopia3.txt", same, held="leave")  # undecided: stays in .batches/
    wait("processing and OCR", all_processed)
    for name in ("protokol.txt", "raport.pdf", "poczta.eml", "skan.pdf", "umowa.txt",
                 "kopia1.txt", "kopia2.txt"):  # fmt: skip
        post(pc, f"/documents/{docs[name]}/lifecycle", {"action": "publish", "expected": "draft"})
    post(pc, f"/documents/{docs['umowa.txt']}/lifecycle",
         {"action": "archive", "expected": "published"})  # fmt: skip
    # Versions: version 2 published, version 1 deleted permanently, version 3 waits (draft).
    doc = docs["protokol.txt"]
    for body in ("Protokół odbioru, wersjadruga, poprawiony.", "Protokół, wersja trzecia."):
        post(pc, f"/documents/{doc}/versions", {"note": ""},
             files={"file": ("protokol.txt", body.encode(), "text/plain")})  # fmt: skip
    wait("new versions processed", all_processed)
    with rt.session_factory() as db:
        by_no = {v.version_no: v.id for v in db.scalars(select(Version).where(
            Version.document_id == uuid.UUID(doc)))}  # fmt: skip
    post(pc, f"/documents/{doc}/lifecycle", {"action": "publish_version", "expected": "published",
                                             "version": str(by_no[2])})  # fmt: skip
    post(ac, f"/documents/{doc}/versions/{by_no[1]}/delete",
         {"confirm": "1", "reason": "duplicate"})  # fmt: skip
    # A category on two documents.
    r = ac.post("/admin/categories", data={"name": "Protokoły testowe",
                "csrf_token": csrf(ac, "/admin/categories")}, follow_redirects=False)  # fmt: skip
    assert r.status_code == 303, r.status_code
    (category_id,) = sql("SELECT id FROM doc_categories")[0]
    for name in ("protokol.txt", "raport.pdf"):
        page = pc.get(f"/documents/{docs[name]}").text
        title = re.search(r'name="title"[^>]* value="([^"]*)"', page)
        post(pc, f"/documents/{docs[name]}/metadata", {"categories_form": "1",
             "category": [str(category_id)], "title": title.group(1) if title else ""})  # fmt: skip
    wait("previews of the PDF files", previews_settled)
    wait("search index", index_clean, 120)
    users = {"admin": admin.username, "publisher": publisher.username, "reader": reader.username}
    save({"docs": docs, "held_batch": batch, "users": users})


def inflight() -> None:
    state = load()
    pc = user_client(state["users"]["publisher"])
    pending = upload(pc, "zalegly.txt", f"Plik {PENDING_WORD} czeka w kolejce.".encode())
    busy = upload(pc, "przerwany.txt", f"Plik {PROCESSING_WORD} w trakcie.".encode())
    # As if a worker had taken it when the backup was made.
    with rt.session_factory.begin() as db:
        db.execute(text(
            "UPDATE doc_versions SET processing_status = 'processing', processing_started_at = "
            "now(), processing_attempts = 1 WHERE document_id = :d"), {"d": busy})  # fmt: skip
    raport = state["docs"]["raport.pdf"]
    post(pc, f"/documents/{raport}/metadata", {"title": f"Raport {RENAMED_WORD}"})
    # A deletion whose file removal had not finished; restore_test.sh adds the file to the
    # archive of the backup, restore.sh must remove it again.
    key = uuid.uuid4().hex
    with rt.session_factory.begin() as db:
        db.execute(text("INSERT INTO doc_file_deletions (storage_key) VALUES (:k)"), {"k": key})
    state.update(inflight={"pending": pending, "busy": busy}, tombstone=key)
    save(state)
    print(f"tombstone {key}")


def table_digest(table: str, columns: str, where: str = "true") -> tuple[int, str]:
    (row,) = sql(
        f"SELECT count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) "
        f"FROM (SELECT {columns} FROM {table} WHERE {where}) t"
    )
    return int(row[0]), str(row[1])


def digests(state: dict[str, Any]) -> dict[str, Any]:
    inflight = list(state.get("inflight", {}).values())  # none in make update-test
    inflight_docs = "('" + "','".join(inflight) + "')" if inflight else "(NULL::uuid)"
    not_inflight = (
        f"version_id NOT IN (SELECT id FROM doc_versions WHERE document_id IN {inflight_docs})"
        if inflight
        else "true"
    )
    return {
        "users": table_digest("users", "id, username, display_name, source, is_active"),
        "roles": table_digest("roles", "*"),
        "role_permissions": table_digest("role_permissions", "*"),
        "user_roles": table_digest("user_roles", "*"),
        "doc_documents": table_digest(
            "doc_documents", "*", f"id NOT IN {inflight_docs}" if inflight else "true"),
        "doc_versions": table_digest(
            "doc_versions", "id, document_id, version_no, kind, original_filename, size_bytes, "
            "sha256, storage_key, uploaded_by, uploaded_at, note"),
        "doc_versions_processed": table_digest(
            "doc_versions",
            "id, processing_status, processing_attempts, processed_at, ocr_status, page_count",
            f"document_id NOT IN {inflight_docs}" if inflight else "true"),
        "doc_email_metadata": table_digest("doc_email_metadata", "*"),
        "doc_categories": table_digest("doc_categories", "*"),
        "doc_document_categories": table_digest("doc_document_categories", "*"),
        "ing_parts": table_digest("ing_parts", "*", not_inflight),
        "audit_log": table_digest("audit_log", "*", f"id <= {state['audit_max_id']}"),
    }  # fmt: skip


def snapshot() -> None:
    state = load()
    state["searches"] = {
        who: {q: results(user_client(name), q) for q in QUERIES}
        for who, name in state["users"].items()
    }
    state["previews"] = {
        str(vid): pages
        for vid, pages in sql(
            "SELECT id, preview_pages FROM doc_versions WHERE preview_status = 'ready'"
        )
    }
    state["audit_max_id"] = int(sql("SELECT max(id) FROM audit_log")[0][0])
    state["digests"] = digests(state)
    save(state)
    print(f"snapshot: {len(state['previews'])} previews, "
          f"{sum(len(v) for v in state['searches']['admin'].values())} admin hits")  # fmt: skip


def check_target() -> None:
    state = load()
    print("== reconciliation after the restore (the queue was not in the backup)")
    wait("the waiting and the interrupted upload processed", all_processed, 300)
    for which, doc in state["inflight"].items():
        (status,) = sql("SELECT processing_status FROM doc_versions WHERE document_id = :d",
                        d=doc)[0]  # fmt: skip
        check(status == "done", f"{which} upload: {status}")
    wait("search index", index_clean, 120)
    check(index_clean(), "search-check clean")
    wait("previews rendered again", previews_settled, 300)
    ready = {
        str(vid): pages
        for vid, pages, key in sql(
            "SELECT id, preview_pages, storage_key FROM doc_versions WHERE preview_status = 'ready'"
        )
        if storage.preview_page(key, 1).is_file()
    }
    check(ready == state["previews"], f"previews: {len(ready)} ready with files, "
          f"{len(state['previews'])} before the backup")  # fmt: skip
    held = Path(settings.storage_dir) / ".batches" / state["held_batch"]
    check(held.is_dir() and any(held.iterdir()), "the undecided possible duplicate (.batches/) "
          "is restored")  # fmt: skip
    key = state["tombstone"]
    check(not storage.original_path(key).exists(), "a file of a deleted version that came back "
          "from the archive is removed again")  # fmt: skip
    check(not sql("SELECT 1 FROM doc_file_deletions WHERE storage_key = :k", k=key),
          "its deletion row is done")  # fmt: skip
    print("== the same data")
    after = digests(state)
    for table, value in state["digests"].items():
        check(tuple(after[table]) == tuple(value), f"{table}: {value[0]} rows identical")
    print("== what the users see")
    for who, name in state["users"].items():
        c = user_client(name)
        same = sum(results(c, q) == old for q, old in state["searches"][who].items())
        check(same == len(QUERIES), f"{who}: same results in the same order for "
              f"{same}/{len(QUERIES)} queries")  # fmt: skip
    pc = user_client(state["users"]["publisher"])
    for word, doc in ((PENDING_WORD, state["inflight"]["pending"]),
                      (PROCESSING_WORD, state["inflight"]["busy"]),
                      (RENAMED_WORD, state["docs"]["raport.pdf"])):  # fmt: skip
        check(results(pc, word) == [doc], f"found after the reconciliation: {word}")
    ac = user_client(state["users"]["admin"])
    check(ac.get(f"/documents/{state['docs']['protokol.txt']}").status_code == 200,
          "document page with its version history opens")  # fmt: skip


def compare() -> None:
    """After update.sh / rollback.sh: nothing the users see or the database holds changed."""
    state = load()
    wait("search index", index_clean, 120)
    check(index_clean(), "search-check clean")
    wait("previews", previews_settled, 300)
    ready = {
        str(vid): pages
        for vid, pages, key in sql(
            "SELECT id, preview_pages, storage_key FROM doc_versions WHERE preview_status = 'ready'"
        )
        if storage.preview_page(key, 1).is_file()
    }
    check(ready == state["previews"], f"previews: {len(ready)} ready with files, "
          f"{len(state['previews'])} before")  # fmt: skip
    after = digests(state)
    for table, value in state["digests"].items():
        check(tuple(after[table]) == tuple(value), f"{table}: {value[0]} rows identical")
    for who, name in state["users"].items():
        c = user_client(name)
        same = sum(results(c, q) == old for q, old in state["searches"][who].items())
        check(same == len(QUERIES), f"{who}: same results in the same order for "
              f"{same}/{len(QUERIES)} queries")  # fmt: skip
    ac = user_client(state["users"]["admin"])
    page = ac.get(f"/documents/{state['docs']['protokol.txt']}")
    check(page.status_code == 200, "document page with its version history opens")


if __name__ == "__main__":
    mode = sys.argv[1]
    {
        "seed": seed,
        "inflight": inflight,
        "snapshot": snapshot,
        "check": check_target,
        "compare": compare,
    }[mode]()
    rt.close()
    if failures:
        print("RESULT: FAILED", failures)
        sys.exit(1)
    print("RESULT: PASSED" if mode in ("check", "compare") else f"{mode}: done")
