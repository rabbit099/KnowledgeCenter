"""Admin panel page "Kategorie" (Phase 5 stage B, ADR-037), permission categories.manage.

List with the number of documents per category, add, rename, delete (a category in use needs a
confirmation; its assignments are removed). Plain POST forms with the CSRF field; they work
without JavaScript. The page sits in the admin panel through the manifest's admin menu item.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from baza_wiedzy.core.audit.service import Actor
from baza_wiedzy.core.auth.deps import Db, require_permission
from baza_wiedzy.core.auth.routes import client_ip
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.registry import ModuleRegistry
from baza_wiedzy.modules.documents import categories
from baza_wiedzy.modules.documents.models import Category

router = APIRouter(prefix="/admin/categories")
Manage = Annotated[CurrentUser, Depends(require_permission("categories.manage"))]
ACTIVE = "/admin/categories"


def _render(
    request: Request, template: str, context: dict[str, Any], *, status: int = 200
) -> Response:
    registry: ModuleRegistry = request.app.state.registry
    user: CurrentUser = request.state.user
    nav = [i for i in registry.menu("admin") if i.permission is None or user.can(i.permission)]
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request, template, {"admin_nav": nav, "active": ACTIVE, **context}, status_code=status
    )


def _get(db: Db, category_id: str) -> Category:
    try:
        key = uuid.UUID(category_id)
    except ValueError:
        raise HTTPException(status_code=404) from None
    found = db.get(Category, key)
    if found is None:
        raise HTTPException(status_code=404)
    return found


def _list(
    request: Request,
    db: Db,
    *,
    error: categories.CategoryError | None = None,
    editing: uuid.UUID | None = None,
    typed: str = "",
    status: int = 200,
) -> Response:
    context = {
        "categories": categories.all_categories(db),
        "counts": categories.assignment_counts(db),
        "done": request.query_params.get("done"),
        "error": error,
        "editing": editing,
        "typed": typed,
        "max_name": categories.MAX_NAME,
    }
    return _render(request, "documents/admin_categories.html", context, status=status)


def _actor(user: CurrentUser) -> Actor:
    return Actor(user.id, user.username)


@router.get("", include_in_schema=False)
def categories_list(request: Request, db: Db, user: Manage) -> Response:
    return _list(request, db)


@router.post("", include_in_schema=False)
def category_create(
    request: Request, db: Db, user: Manage, name: Annotated[str, Form(max_length=500)] = ""
) -> Response:
    try:
        categories.create(db, _actor(user), name, ip=client_ip(request))
        db.commit()
    except categories.CategoryError as exc:
        db.rollback()
        return _list(request, db, error=exc, typed=name, status=exc.status_code)
    return RedirectResponse(f"{ACTIVE}?done=created", status_code=303)


@router.post("/{category_id}", include_in_schema=False)
def category_rename(
    request: Request,
    db: Db,
    user: Manage,
    category_id: str,
    name: Annotated[str, Form(max_length=500)] = "",
) -> Response:
    category = _get(db, category_id)
    try:
        changed = categories.rename(db, _actor(user), category, name, ip=client_ip(request))
        db.commit()
    except categories.CategoryError as exc:
        db.rollback()
        return _list(
            request, db, error=exc, editing=category.id, typed=name, status=exc.status_code
        )
    return RedirectResponse(f"{ACTIVE}?done={'saved' if changed else 'unchanged'}", status_code=303)


def _delete_page(
    request: Request,
    db: Db,
    category: Category,
    *,
    error: categories.CategoryError | None = None,
    status: int = 200,
) -> Response:
    context = {
        "category": category,
        "used": categories.assignment_counts(db).get(category.id, 0),
        "error": error,
    }
    return _render(request, "documents/admin_category_delete.html", context, status=status)


@router.get("/{category_id}/delete", include_in_schema=False)
def category_delete_confirm(request: Request, db: Db, user: Manage, category_id: str) -> Response:
    return _delete_page(request, db, _get(db, category_id))


@router.post("/{category_id}/delete", include_in_schema=False)
def category_delete(
    request: Request,
    db: Db,
    user: Manage,
    category_id: str,
    confirm: Annotated[str, Form(max_length=10)] = "",
) -> Response:
    category = _get(db, category_id)
    try:
        categories.delete_category(
            db, _actor(user), category, confirmed=confirm == "yes", ip=client_ip(request)
        )
        db.commit()
    except categories.CategoryError as exc:
        db.rollback()
        return _delete_page(request, db, category, error=exc, status=400)
    return RedirectResponse(f"{ACTIVE}?done=deleted", status_code=303)
