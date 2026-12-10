"""Categories (Phase 5 stage B, ADR-037).

Covers: names unique without regard to letter case and Polish diacritics; validation; the admin
page (create, rename, delete with confirmation, cascade of the assignments) and its audit;
assigning on the document page (who may: owner with documents.upload, documents.edit_any) with
an audit entry of identifiers only; labels for readers (document page, search results); the
search filter (any of the chosen, "without a category", together with a phrase and an
exclusion); the facet counts only documents the user can find (no foreign drafts); the bulk
command line. All data is synthetic.
"""

from __future__ import annotations

import html
import io
import json
import random
import re
import string
import uuid
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from baza_wiedzy.cli import main
from baza_wiedzy.core import runtime
from baza_wiedzy.core.audit.service import Actor
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.db.models import AuditEntry
from baza_wiedzy.core.registry import load_registry
from baza_wiedzy.main import create_app
from baza_wiedzy.modules.documents import categories
from baza_wiedzy.modules.documents.models import Category, Document, DocumentCategory
from baza_wiedzy.modules.ingestion import pipeline
from baza_wiedzy.modules.ingestion import tasks as ingestion_tasks
from baza_wiedzy.modules.search import tasks as search_tasks
from web_helpers import csrf, login, make_user

pytestmark = pytest.mark.integration


def word() -> str:
    return "".join(random.choices(string.ascii_lowercase, k=12))


def tag() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def app(migrated: Settings) -> Iterator[FastAPI]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ingestion_tasks, "enqueue", lambda *a, **k: None)
        patch.setattr(search_tasks.refresh_document, "send", lambda *a, **k: None)
        app = create_app(
            migrated.model_copy(update={"db_pool_size": 4, "db_max_overflow": 0}),
            setup_logging=False,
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
        "manager": make_user(app, custom_codes={"categories.manage"}),
    }
    app.state.users = users
    return {name: login(app, user) for name, user in users.items()}


def upload(c: TestClient, *words: str) -> uuid.UUID:
    data = f"Notatka testowa {' '.join(words)} {uuid.uuid4().hex}.\n".encode()
    response: httpx.Response = c.post(
        "/documents/upload",
        files={"file": ("notatka.txt", data, "application/octet-stream")},
        headers={"HX-Request": "true", "X-CSRF-Token": csrf(c, "/documents/upload")},
        follow_redirects=False,
    )
    assert response.status_code == 204, response.text
    return uuid.UUID(response.headers["hx-redirect"].split("/")[2].split("?")[0])


def process(app: FastAPI, rt: runtime.Runtime, doc_id: uuid.UUID) -> None:
    with app.state.session_factory() as db:
        version_id = db.scalar(select(Document.latest_version_id).where(Document.id == doc_id))
    assert version_id is not None
    assert pipeline.process(rt, version_id) == pipeline.Outcome.DONE


def publish(c: TestClient, doc_id: uuid.UUID) -> None:
    data = {"action": "publish", "expected": "draft", "csrf_token": csrf(c, "/documents")}
    response = c.post(f"/documents/{doc_id}/lifecycle", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text


def doc(
    app: FastAPI, rt: runtime.Runtime, c: TestClient, *words: str, published: bool = True
) -> uuid.UUID:
    doc_id = upload(c, *words)
    process(app, rt, doc_id)
    if published:
        publish(c, doc_id)
    return doc_id


def new_category(app: FastAPI, name: str | None = None) -> uuid.UUID:
    with app.state.session_factory.begin() as db:
        category = categories.create(db, Actor(None, "test"), name or f"Kategoria {tag()}", ip=None)
        return category.id


def set_categories(
    c: TestClient, doc_id: uuid.UUID, *category_ids: uuid.UUID, title: str | None = None
) -> httpx.Response:
    data: dict[str, str | list[str]] = {
        "csrf_token": csrf(c, "/documents"),
        "categories_form": "1",
        "category": [str(cid) for cid in category_ids],
    }
    if title is None:  # what the browser sends: the form holds the current title
        page = c.get(f"/documents/{doc_id}").text
        current = re.search(r'name="title"[^>]* value="([^"]*)"', page)
        title = html.unescape(current.group(1)) if current else ""  # no form: the user may not edit
    data["title"] = title
    response: httpx.Response = c.post(
        f"/documents/{doc_id}/metadata", data=data, follow_redirects=False
    )
    return response


def assigned(app: FastAPI, doc_id: uuid.UUID) -> set[uuid.UUID]:
    with app.state.session_factory() as db:
        return categories.ids_of(db, doc_id)


def search(c: TestClient, q: str, *category: str) -> str:
    response: httpx.Response = c.get(
        "/search", params=[("q", q), *[("category", v) for v in category]]
    )
    assert response.status_code == 200
    return response.text


def found(page: str) -> set[uuid.UUID]:
    return {
        uuid.UUID(m)
        for m in re.findall(r'class="hit-title"><a href="/documents/([0-9a-f-]{36})"', page)
    }


def facet(page: str) -> dict[str, int]:
    """key (category id or "none") -> count, from the facet links."""
    block = re.search(r'<nav class="facet".*?</nav>', page, re.S)
    if block is None:
        return {}
    result = {}
    for href, count in re.findall(r'href="([^"]+)"[^>]*>.*?\((\d+)\)</a>', block.group(0), re.S):
        keys = re.findall(r"category=([0-9a-f-]{36}|none)", href.replace("&amp;", "&"))
        result[keys[0]] = int(count)
    return result


def audit(app: FastAPI, action: str, entity_id: uuid.UUID) -> list[dict[str, object]]:
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(AuditEntry.details)
            .where(AuditEntry.action == action, AuditEntry.entity_id == str(entity_id))
            .order_by(AuditEntry.id)
        )
        return [dict(d or {}) for d in rows]


# --- names -------------------------------------------------------------------------------------


def test_names_are_unique_without_case_and_polish_diacritics(app: FastAPI) -> None:
    t = tag()
    new_category(app, f"  Łódź   Umowy {t} ")
    with app.state.session_factory() as db:
        created = categories.find_by_name(db, f"lodz umowy {t}")
        assert created is not None and created.name == f"Łódź Umowy {t}"  # trimmed, one space
    for twin in (f"ŁÓDŹ UMOWY {t}", f"lodz umowy {t}", f"Lódz  Umówy {t}"):
        with app.state.session_factory() as db, pytest.raises(categories.CategoryError):
            categories.create(db, Actor(None, "test"), twin, ip=None)
    with app.state.session_factory() as db:
        for bad in ("", "   ", "a\x00b", "x​y", "x" * 61):
            with pytest.raises(categories.CategoryError):
                categories.create(db, Actor(None, "test"), bad, ip=None)
        assert categories.clean_name("x" * 60) == "x" * 60


def test_polish_alphabetical_order() -> None:
    names = [
        "żurawie",
        "Zebra",
        "Ćwiczenia",
        "cyrk",
        "Łąki",
        "lato",
        "ósemka",
        "Oferty",
        "2025",
        "ąbc",
        "Azot",
    ]
    ordered = categories.sorted_categories(names, name=lambda n: n)
    assert ordered == [
        "2025",
        "Azot",
        "ąbc",
        "cyrk",
        "Ćwiczenia",
        "lato",
        "Łąki",
        "Oferty",
        "ósemka",
        "Zebra",
        "żurawie",
    ]


# --- admin page --------------------------------------------------------------------------------


def test_admin_page_create_rename_delete_with_audit_and_cascade(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    manager, owner = clients["manager"], clients["owner"]
    t = tag()
    page = manager.get("/admin")  # the admin home leads a categories-only manager here
    assert page.status_code == 200 and "Nowa kategoria" in page.text
    assert '<a href="/admin">' in manager.get("/").text  # the "Administracja" link

    token = csrf(manager, "/admin/categories")
    response = manager.post(
        "/admin/categories", data={"name": f"Faktury {t}", "csrf_token": token},
        follow_redirects=False,
    )  # fmt: skip
    assert response.status_code == 303
    duplicate = manager.post(
        "/admin/categories", data={"name": f"FAKTURY {t}", "csrf_token": token}
    )
    assert duplicate.status_code == 422 and "już istnieje" in duplicate.text
    with app.state.session_factory() as db:
        category = categories.find_by_name(db, f"faktury {t}")
        assert category is not None
        cid = category.id
    assert audit(app, "category.create", cid) == [{"name": f"Faktury {t}"}]

    response = manager.post(
        f"/admin/categories/{cid}", data={"name": f"Faktury VAT {t}", "csrf_token": token},
        follow_redirects=False,
    )  # fmt: skip
    assert response.status_code == 303 and response.headers["location"].endswith("done=saved")
    assert audit(app, "category.rename", cid) == [
        {"before": f"Faktury {t}", "after": f"Faktury VAT {t}"}
    ]

    doc_a, doc_b = doc(app, rt, owner, word()), doc(app, rt, owner, word())
    for d in (doc_a, doc_b):
        assert set_categories(owner, d, cid).status_code == 303

    # In use: a confirmation is needed; without it nothing is deleted.
    confirm_page = manager.get(f"/admin/categories/{cid}/delete")
    assert "2 dokumenty mają tę kategorię" in confirm_page.text
    refused = manager.post(f"/admin/categories/{cid}/delete", data={"csrf_token": token})
    assert refused.status_code == 400 and assigned(app, doc_a) == {cid}
    response = manager.post(
        f"/admin/categories/{cid}/delete", data={"confirm": "yes", "csrf_token": token},
        follow_redirects=False,
    )  # fmt: skip
    assert response.status_code == 303
    assert assigned(app, doc_a) == assigned(app, doc_b) == set()  # the documents stay
    with app.state.session_factory() as db:
        assert db.get(Category, cid) is None
        assert db.get(Document, doc_a) is not None
        left = db.scalar(select(DocumentCategory).where(DocumentCategory.category_id == cid))
        assert left is None
    assert audit(app, "category.delete", cid) == [{"name": f"Faktury VAT {t}", "assignments": 2}]


# --- permissions -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "admin_area"),
    [("reader", False), ("owner", False), ("admin", True), ("manager", True)],
)
def test_administration_link_and_page_only_for_admin_menu_permissions(
    clients: dict[str, TestClient], who: str, admin_area: bool
) -> None:
    """A Reader (and a Publisher) sees no "Administracja" link and gets 403 on /admin; a role
    with only categories.manage sees the link and lands on "Kategorie"."""
    c = clients[who]
    home = c.get("/").text
    assert ('<a href="/admin">' in home) is admin_area
    response = c.get("/admin", follow_redirects=False)
    if admin_area:
        assert response.status_code == 303
    else:
        assert response.status_code == 403
        assert "/admin/" not in c.get("/search").text
    if who == "manager":
        assert response.headers["location"] == "/admin/categories"


@pytest.mark.parametrize(
    ("who", "manage"),
    [("reader", False), ("owner", False), ("edit_any", False), ("admin", True), ("manager", True)],
)
def test_who_manages_categories(clients: dict[str, TestClient], who: str, manage: bool) -> None:
    c = clients[who]
    assert c.get("/admin/categories").status_code == (200 if manage else 403)
    response = c.post(
        "/admin/categories",
        data={
            "name": f"Matryca {tag()}",
            "csrf_token": csrf(c, "/documents" if who != "manager" else "/admin/categories"),
        },
        follow_redirects=False,
    )
    assert response.status_code == (303 if manage else 403)


@pytest.mark.parametrize(
    ("who", "allowed"),
    [
        ("owner", True),
        ("edit_any", True),
        ("admin", True),
        ("other_publisher", False),
        ("reader", False),
        ("manager", False),  # managing categories is not editing documents
    ],
)
def test_who_assigns_categories(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    who: str,
    allowed: bool,
) -> None:
    cid = new_category(app)
    doc_id = doc(app, rt, clients["owner"], word())
    response = set_categories(clients[who], doc_id, cid)
    if allowed:
        assert response.status_code == 303
        assert assigned(app, doc_id) == {cid}
    else:
        assert response.status_code in (403, 404)
        assert assigned(app, doc_id) == set()


def test_assignment_audit_has_identifiers_only_and_labels_are_shown(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, reader = clients["owner"], clients["reader"]
    secret = word()
    first, second = new_category(app, f"Alfa {tag()}"), new_category(app, f"Beta {tag()}")
    doc_id = doc(app, rt, owner, secret)
    title = f"Tytuł {word()}"
    assert set_categories(owner, doc_id, first, second, title=title).status_code == 303
    assert set_categories(owner, doc_id, second).status_code == 303
    assert (
        set_categories(owner, doc_id, second)
        .headers["location"]
        .endswith("done=metadata_unchanged")
    )
    entries = audit(app, "document.categories_change", doc_id)
    assert entries == [
        {"added": sorted([str(first), str(second)]), "removed": [], "source": "page"},
        {"added": [], "removed": [str(first)], "source": "page"},
    ]
    with app.state.session_factory() as db:
        names = [
            c.name for c in db.scalars(select(Category).where(Category.id.in_([first, second])))
        ]
    dumped = json.dumps(entries)
    assert title not in dumped and not any(n in dumped for n in names)

    with app.state.session_factory() as db:
        second_row = db.get(Category, second)
        assert second_row is not None
        second_name = second_row.name
    assert second_name in reader.get(f"/documents/{doc_id}").text
    assert second_name in search(reader, secret)
    # A reader sees the labels but no form to change them.
    assert 'name="categories_form"' not in reader.get(f"/documents/{doc_id}").text
    assert 'name="categories_form"' in owner.get(f"/documents/{doc_id}").text


def test_unknown_category_is_refused(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    doc_id = doc(app, rt, clients["owner"], word())
    response = set_categories(clients["owner"], doc_id, uuid.uuid4())
    assert response.status_code == 422 and "już nie istnieje" in response.text
    assert assigned(app, doc_id) == set()


# --- search ------------------------------------------------------------------------------------


def test_filter_any_of_the_chosen_none_phrase_and_exclusion(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, reader = clients["owner"], clients["reader"]
    common, minus = word(), word()
    a, b = new_category(app), new_category(app)
    in_a = doc(app, rt, owner, common, "ala")
    in_b = doc(app, rt, owner, common, "ola")
    in_ab = doc(app, rt, owner, common, minus)
    bare = doc(app, rt, owner, common, "ela")
    set_categories(owner, in_a, a)
    set_categories(owner, in_b, b)
    set_categories(owner, in_ab, a, b)

    assert found(search(reader, common)) == {in_a, in_b, in_ab, bare}
    assert found(search(reader, common, str(a))) == {in_a, in_ab}
    assert found(search(reader, common, str(a), str(b))) == {in_a, in_b, in_ab}  # OR
    assert found(search(reader, common, "none")) == {bare}
    # "Without a category" does not combine with categories: the categories win.
    assert found(search(reader, common, "none", str(b))) == {in_b, in_ab}
    # Unknown or broken values are ignored.
    assert found(search(reader, common, str(uuid.uuid4()), "xyz")) == {in_a, in_b, in_ab, bare}
    # Together with a phrase and an exclusion.
    assert found(search(reader, f'"testowa {common}" -{minus}', str(a))) == {in_a}
    assert found(search(reader, f"{common} -{minus}", str(b))) == {in_b}
    # The filter shows as chosen and the filter panel is open.
    page = search(reader, common, str(a))
    assert f'value="{a}" checked' in page and '<details class="search-filters" open>' in page


def test_facet_counts_only_what_the_user_can_find(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, other, reader = clients["owner"], clients["other_publisher"], clients["reader"]
    common = word()
    cat = new_category(app)
    published = [doc(app, rt, owner, common) for _ in range(2)]
    owner_draft = doc(app, rt, owner, common, published=False)
    foreign_draft = doc(app, rt, other, common, published=False)
    bare = doc(app, rt, owner, common)
    for d in (*published, owner_draft):
        set_categories(owner, d, cat)
    set_categories(other, foreign_draft, cat)

    assert facet(search(reader, common)) == {str(cat): 2, "none": 1}
    assert facet(search(owner, common)) == {str(cat): 3, "none": 1}  # own draft, not other's
    assert facet(search(other, common)) == {str(cat): 3, "none": 1}  # own draft, not owner's
    assert facet(search(clients["admin"], common)) == {str(cat): 4, "none": 1}
    # The facet stays the same on every page of the results and with a filter it describes
    # the filtered results.
    assert facet(search(reader, common, str(cat))) == {str(cat): 2}
    assert facet(search(reader, common, "none")) == {"none": 1}
    assert found(search(reader, common, "none")) == {bare}


def test_facet_is_counted_over_all_pages(
    app: FastAPI, rt: runtime.Runtime, clients: dict[str, TestClient]
) -> None:
    owner, reader = clients["owner"], clients["reader"]
    common = word()
    cat = new_category(app)
    docs = [doc(app, rt, owner, common) for _ in range(23)]  # more than one page (20)
    for d in docs[:21]:
        set_categories(owner, d, cat)
    page_two = reader.get("/search", params={"q": common, "page": "2"}).text
    assert facet(page_two) == {str(cat): 21, "none": 2}


# --- command line ------------------------------------------------------------------------------


def test_cli_assigns_in_bulk_with_audit(
    app: FastAPI,
    rt: runtime.Runtime,
    clients: dict[str, TestClient],
    migrated: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated.database_url)
    monkeypatch.setenv("REDIS_URL", migrated.redis_url)
    monkeypatch.setenv("SECRET_KEY", migrated.secret_key)
    owner = clients["owner"]
    docs = [doc(app, rt, owner, word(), published=False) for _ in range(3)]
    t = tag()
    name = f"Import {t}"

    assert main(["categories", "assign", "--category", name, "--document", str(docs[0])]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{docs[0]}\n# komentarz\n\n{docs[1]}  # x\n"))
    code = main(
        ["categories", "assign", "--category", f"IMPORT {t}", "--create-missing",
         "--ids-file", "-", "--document", str(docs[2])]
    )  # fmt: skip
    assert code == 0
    with app.state.session_factory() as db:
        category = categories.find_by_name(db, name)
        assert category is not None and category.name == f"IMPORT {t}"
        cid = category.id
    assert all(assigned(app, d) == {cid} for d in docs)
    for d in docs:
        assert audit(app, "document.categories_change", d) == [
            {"added": [str(cid)], "removed": [], "source": "cli"}
        ]
    # Again: nothing changes, nothing is audited.
    assert main(["categories", "assign", "--category", name, "--document", str(docs[0])]) == 0
    assert "0 document(s); 1 already" in capsys.readouterr().out
    # Remove; an unknown document stops everything before a change.
    assert main(
        ["categories", "assign", "--category", name, "--remove",
         "--document", str(docs[1]), "--document", str(uuid.uuid4())]
    ) == 1  # fmt: skip
    assert assigned(app, docs[1]) == {cid}
    assert main(
        ["categories", "assign", "--category", name, "--remove", "--document", str(docs[1])]
    ) == 0  # fmt: skip
    assert assigned(app, docs[1]) == set()
    with app.state.session_factory() as db:
        who = db.scalars(
            select(AuditEntry.actor_label).where(
                AuditEntry.action == "document.categories_change",
                AuditEntry.entity_id == str(docs[1]),
            )
        ).all()
    assert set(who) == {"cli"}
    capsys.readouterr()
    assert main(["categories", "list"]) == 0
    assert f"{cid}       2  IMPORT {t}" in capsys.readouterr().out
