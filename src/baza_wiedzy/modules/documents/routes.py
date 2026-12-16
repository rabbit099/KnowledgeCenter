"""Pages of the documents module: my documents, upload, document details, lifecycle actions
(publish, unpublish, archive, restore; ordinary POST forms, work without JavaScript) and the
download of the original (ADR-025). Phase 5 stage A (ADR-036): new versions, the version
history with "publish this version" and the download of each version, title and description.

Upload takes several files at once and works without JavaScript too (plain multipart POST; the
CSRF token is the first form field, see core/auth/csrf.py); HTMX and a small script (drag and
drop, limits checked before sending) only improve it. Results per file: batches.py, ADR-032.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from baza_wiedzy.core.audit.service import Actor, record
from baza_wiedzy.core.auth.deps import Db, require_any_permission, require_permission, require_user
from baza_wiedzy.core.auth.routes import client_ip
from baza_wiedzy.core.db.models import User
from baza_wiedzy.core.events import (
    DOCUMENT_METADATA_CHANGED,
    DOCUMENT_PUBLISHED,
    DOCUMENT_VERSION_DELETED,
    DOCUMENT_VERSION_UPLOADED,
)
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.core.web.i18n import N_
from baza_wiedzy.modules.documents import (
    batches,
    categories,
    deletion,
    download,
    filenames,
    lifecycle,
    upload,
    versions,
)
from baza_wiedzy.modules.documents.filetypes import UnsupportedFile
from baza_wiedzy.modules.documents.models import DONE, PENDING, PROCESSING
from baza_wiedzy.modules.documents.services import api
from baza_wiedzy.modules.documents.storage import get_storage

router = APIRouter(prefix="/documents")

Uploader = Annotated[CurrentUser, Depends(require_permission("documents.upload"))]
Lister = Annotated[
    CurrentUser, Depends(require_any_permission("documents.upload", "documents.read_drafts"))
]
AnyUser = Annotated[CurrentUser, Depends(require_user)]
MB = 1024 * 1024
MULTIPART_OVERHEAD = 64 * 1024  # headers of the multipart body around the files
EXTRA_FILES = 50  # files beyond UPLOAD_MAX_FILES still parsed, only to be listed as refused
TOTAL_TOO_LARGE = N_(
    "The files are together larger than the allowed size (%(mb)s MB). Upload them in several parts."
)
TOO_MANY_FILES = N_("Too many files in one upload: at most %(n)s. Upload them in several parts.")
MORE_THAN_LIMIT = N_("More files than one upload accepts (%(n)s); upload this one again.")
SAVE_FAILED = N_("The file could not be saved. Try again.")
log = logging.getLogger(__name__)


def _render(
    request: Request, template: str, context: dict[str, Any], status: int = 200
) -> Response:
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, template, context, status_code=status)


def _page(value: str) -> int:
    try:
        return max(1, int(value))
    except ValueError:
        return 1


@router.get("", include_in_schema=False)
def my_documents(
    request: Request,
    db: Db,
    user: Lister,
    q: str = "",
    scope: str = "own",
    page: str = "1",
    author: str = "",
    batch: str = "",
) -> Response:
    scope = "all" if scope == "all" and user.can("documents.read_drafts") else "own"
    show_authors = api.can_see_authors(user)
    owner_id = None
    if show_authors and author:  # ignored for everyone else (no hint that the account exists)
        try:
            owner_id = uuid.UUID(author)
        except ValueError:
            owner_id = None
    result = api.list_documents(
        db, user, q=q.strip(), scope=scope, page=_page(page), owner_id=owner_id
    )
    busy = any(_busy(row[1]) for row in result.items)
    # "A newer version waits for publication": for the owner and holders of publish_any.
    waiting = {
        document.id
        for document, _version, _author in result.items
        if document.status == api.STATUS_PUBLISHED
        and document.published_version_id is not None
        and document.latest_version_id != document.published_version_id
        and (document.owner_id == user.id or user.can("documents.publish_any"))
    }
    filters = {"q": q, "scope": "all" if owner_id else scope}
    if owner_id:
        filters["author"] = str(owner_id)
    context = {
        "result": result,
        "filters": filters,
        "busy": busy,
        "waiting": waiting,
        "show_authors": show_authors,
        "owners": api.visible_owners(db, user) if show_authors else [],
        "batch": _batch_view(request, db, user, batch) if batch else None,
        "done": request.query_params.get("done"),
    }
    partial = request.headers.get("hx-request") == "true"
    template = "documents/_table.html" if partial else "documents/list.html"
    return _render(request, template, context)


def _upload_context(settings: Any, **extra: Any) -> dict[str, Any]:
    return {
        "max_mb": settings.max_upload_mb,
        "max_files": settings.upload_max_files,
        "max_total_mb": settings.upload_total_mb,
        **extra,
    }


def _batch_view(
    request: Request, db: Db, user: CurrentUser, batch_id: str
) -> dict[str, Any] | None:
    """Rows of the user's own upload batch with the counts, or None (unknown or someone else's)."""
    store = batches.BatchStore(request.app.state.settings.storage_dir)
    rows = store.load(batch_id, user.id)
    if rows is None:
        return None
    for row in rows:
        if row["status"] == batches.HELD:
            row["duplicates"] = api.visible_duplicates(db, user, row["sha256"])
    counts = {
        status: sum(1 for row in rows if row["status"] == status)
        for status in (batches.UPLOADED, batches.HELD, batches.SKIPPED, batches.REJECTED)
    }
    hours = request.app.state.settings.upload_batch_hours
    return {"id": batch_id, "rows": rows, "counts": counts, "hours": hours}


@router.get("/upload", include_in_schema=False)
def upload_form(request: Request, user: Uploader) -> Response:
    context = _upload_context(request.app.state.settings)
    return _render(request, "documents/upload.html", context)


async def _chunks(file: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await file.read(upload.CHUNK):
        yield chunk


def _redirect(request: Request, target: str) -> Response:
    if request.headers.get("hx-request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def _rejected(name: str, reason: str, *, too_large: bool = False, **values: Any) -> dict[str, Any]:
    return {
        "name": name,
        "status": batches.REJECTED,
        "reason": reason,
        "values": values,
        "too_large": too_large,
    }


@router.post("/upload", include_in_schema=False)
async def upload_file(request: Request, db: Db, user: Uploader) -> Response:
    """One or more files (field "files"; "file" still accepted). Each file is checked, stored,
    audited and announced on its own: a refused file never stops the others (ADR-032)."""
    settings = request.app.state.settings
    max_bytes = settings.max_upload_mb * MB
    limit = settings.upload_max_files

    def error(message: str, status: int, **values: Any) -> Response:
        context = _upload_context(settings, error=message, error_values=values)
        return _render(request, "documents/_upload_form.html", context, status)

    declared = request.headers.get("content-length")
    total_limit = settings.upload_total_mb * MB + MULTIPART_OVERHEAD
    if declared and declared.isdigit() and int(declared) > total_limit:
        return error(TOTAL_TOO_LARGE, 413, mb=settings.upload_total_mb)
    storage = get_storage(request.app.state)
    storage.cleanup_incoming()  # orphans of interrupted uploads (older than an hour)
    store = batches.BatchStore(settings.storage_dir)
    store.cleanup(settings.upload_batch_hours * 3600)
    try:
        form = await request.form(max_files=limit + EXTRA_FILES, max_fields=10)
    except StarletteHTTPException:
        return error(TOO_MANY_FILES, 413, n=limit)
    files = [
        item
        for field in ("files", "file")
        for item in form.getlist(field)
        if isinstance(item, UploadFile) and item.filename
    ]
    if not files:
        return error(N_("Choose a file to upload."), 422)
    title = str(form.get("title") or "") if len(files) == 1 else ""
    actor = Actor(user.id, user.username)
    batch_id = store.new_id()
    rows: list[dict[str, Any]] = []
    try:
        for index, file in enumerate(files):
            raw_name = file.filename or ""
            if index >= limit:
                rows.append(_rejected(filenames.sanitize(raw_name), MORE_THAN_LIMIT, n=limit))
                continue
            rows.append(
                await _upload_one(
                    request, db, user, actor, store, batch_id, index, file, max_bytes, title
                )
            )
    finally:
        for file in files:
            await file.close()
    if len(rows) == 1 and rows[0]["status"] == batches.UPLOADED:
        return _redirect(request, f"/documents/{rows[0]['document_id']}?done=uploaded")
    if len(rows) == 1 and rows[0]["status"] == batches.REJECTED:
        status = 413 if rows[0]["too_large"] else 422
        return error(rows[0]["reason"], status, **rows[0]["values"])
    store.save(batch_id, user.id, rows)
    return _redirect(request, f"/documents?batch={batch_id}")


async def _upload_one(
    request: Request,
    db: Db,
    user: CurrentUser,
    actor: Actor,
    store: batches.BatchStore,
    batch_id: str,
    index: int,
    file: UploadFile,
    max_bytes: int,
    title: str,
) -> dict[str, Any]:
    raw_name = file.filename or ""
    storage = get_storage(request.app.state)
    received: upload.Received | None = None
    try:
        received = await upload.receive(_chunks(file), storage, max_bytes)

        def save() -> dict[str, Any]:
            filename, _kind = upload.check(received, raw_name)
            if api.visible_duplicates(db, user, received.sha256):
                os.replace(received.path, store.held_path(batch_id, index))
                return {
                    "name": filename,
                    "status": batches.HELD,
                    "sha256": received.sha256,
                    "size": received.size,
                    "title": title,
                }
            done = upload.create(
                db,
                storage,
                received,
                actor=actor,
                raw_filename=raw_name,
                title=title,
                preview_auto=request.app.state.settings.preview_auto,
                ip=client_ip(request),
            )
            db.commit()
            return {
                "name": filename,
                "status": batches.UPLOADED,
                "document_id": str(done.document.id),
                "version_id": str(done.version.id),
            }

        row = await run_in_threadpool(save)
    except upload.UploadTooLarge as exc:
        return _rejected(filenames.sanitize(raw_name), exc.message, too_large=True)
    except UnsupportedFile as exc:
        return _rejected(filenames.sanitize(raw_name), exc.message)
    except Exception as exc:  # one broken file never stops the others
        if received is not None:
            received.path.unlink(missing_ok=True)  # not yet stored: nothing else refers to it
        await run_in_threadpool(db.rollback)
        log.error("upload of one file failed: %s", type(exc).__name__)
        return _rejected(filenames.sanitize(raw_name), SAVE_FAILED)
    if row["status"] == batches.UPLOADED:
        _announce(request, row)
    return row


def _announce(request: Request, row: dict[str, Any]) -> None:
    # After the commit: ingestion (if enabled) enqueues processing. If this is lost (Redis
    # down), the version stays "pending" and the worker re-enqueues it at start.
    request.app.state.events.publish(
        DOCUMENT_VERSION_UPLOADED,
        {"document_id": row["document_id"], "version_id": row["version_id"]},
    )


@router.post("/upload/batches/{batch_id}/{row}", include_in_schema=False)
def decide_duplicate(
    request: Request,
    db: Db,
    user: AnyUser,
    batch_id: str,
    row: int,
    decision: Annotated[str, Form()] = "",
) -> Response:
    """ "Wgraj mimo to" (keep) or "Pomiń" (skip) for a file held as a possible duplicate.

    Any logged-in user (batches belong to the user who uploaded): a held new version may come
    from documents.edit_any without documents.upload; a new document still needs upload."""
    if not (user.can("documents.upload") or user.can("documents.edit_any")):
        raise HTTPException(status_code=403)
    if decision not in ("keep", "skip"):
        raise HTTPException(status_code=422)
    settings = request.app.state.settings
    store = batches.BatchStore(settings.storage_dir)
    uploaded: dict[str, Any] | None = None
    with store.locked(batch_id, user.id) as found:
        if found is None:
            raise HTTPException(status_code=404)
        rows, save = found
        if not 0 <= row < len(rows):
            raise HTTPException(status_code=404)
        entry = rows[row]
        if not entry.get("target") and not user.can("documents.upload"):
            raise HTTPException(status_code=403)
        if entry["status"] == batches.HELD:  # otherwise decided already (another tab): no-op
            held = store.held_path(batch_id, row)
            if decision == "skip" or not held.exists():
                held.unlink(missing_ok=True)
                entry["status"] = batches.SKIPPED
            elif entry.get("target"):  # a new version of an existing document (Phase 5)
                received = upload.Received(path=held, size=entry["size"], sha256=entry["sha256"])
                try:
                    new = versions.create_version(
                        db,
                        get_storage(request.app.state),
                        received,
                        user=user,
                        document_id=uuid.UUID(entry["target"]),
                        raw_filename=entry["name"],
                        note=entry.get("note", ""),
                        preview_auto=request.app.state.settings.preview_auto,
                        ip=client_ip(request),
                    )
                    db.commit()
                except (versions.VersionError, UnsupportedFile) as exc:
                    db.rollback()
                    held.unlink(missing_ok=True)
                    entry.update(_rejected(entry["name"], exc.message, **_values(exc)))
                else:
                    entry.update(
                        status=batches.UPLOADED,
                        document_id=str(new.document.id),
                        version_id=str(new.version.id),
                    )
                    uploaded = entry
            else:
                received = upload.Received(path=held, size=entry["size"], sha256=entry["sha256"])
                try:
                    done = upload.create(
                        db,
                        get_storage(request.app.state),
                        received,
                        actor=Actor(user.id, user.username),
                        raw_filename=entry["name"],
                        title=entry.get("title", ""),
                        preview_auto=request.app.state.settings.preview_auto,
                        ip=client_ip(request),
                    )
                    db.commit()
                except UnsupportedFile as exc:
                    entry.update(_rejected(entry["name"], exc.message))
                else:
                    entry.update(
                        status=batches.UPLOADED,
                        document_id=str(done.document.id),
                        version_id=str(done.version.id),
                    )
                    uploaded = entry
            save()
    if uploaded is not None:
        _announce(request, uploaded)
    return RedirectResponse(f"/documents?batch={batch_id}", status_code=303)


def _values(exc: Exception) -> dict[str, Any]:
    return dict(getattr(exc, "values", {}))


def _busy(version: api.Version) -> bool:
    """The page polls while the text pass or OCR is under way."""
    return version.processing_status in (PENDING, PROCESSING) or version.ocr_status in (
        api.OCR_QUEUED,
        api.OCR_RUNNING,
    )


def _ocr_context(request: Request, user: CurrentUser, document: api.Document) -> dict[str, Any]:
    settings = request.app.state.settings
    return {
        "can_act": api.can_reprocess(user, document),
        "ocr_enabled": settings.ocr_enabled,
        "ocr_auto_max_pages": settings.ocr_auto_max_pages,
        "ocr_max_pages": settings.ocr_max_pages,
    }


def _document_key(document_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(document_id)
    except ValueError:
        raise HTTPException(status_code=404) from None


def _visible(db: Db, user: CurrentUser, document_id: str) -> api.Document:
    key = _document_key(document_id)
    document = api.get_visible_document(db, user, key)
    if document is None:
        # 404, not 403: the existence of other people's drafts is not revealed.
        raise HTTPException(status_code=404)
    return document


def _shown(db: Db, user: CurrentUser, document: api.Document) -> tuple[api.Version, list[Any]]:
    """(the version the page shows, all versions newest first)."""
    all_versions = api.versions_of(db, document)
    wanted = versions.shown_version_id(user, document)
    shown = next((v for v in all_versions if v.id == wanted), all_versions[0])
    return shown, all_versions


def _uploader_names(db: Db, user: CurrentUser, rows: list[api.Version]) -> dict[uuid.UUID, str]:
    """Names of the people who uploaded versions: own name always, others only for
    can_see_authors (ADR-030)."""
    ids = {v.uploaded_by for v in rows}
    if not api.can_see_authors(user):
        ids &= {user.id}
    if not ids:
        return {}
    name = func.coalesce(User.display_name, User.username)
    return {
        row[0]: str(row[1]) for row in db.execute(select(User.id, name).where(User.id.in_(ids)))
    }


def _detail(
    request: Request,
    db: Db,
    user: CurrentUser,
    document: api.Document,
    *,
    error: str | None = None,
    error_values: dict[str, Any] | None = None,
    status: int = 200,
) -> Response:
    shown, all_versions = _shown(db, user, document)
    history = versions.can_see_history(user, document)
    published = next((v for v in all_versions if v.id == document.published_version_id), None)
    settings = request.app.state.settings
    context = {
        "document": document,
        "version": shown,
        "published_version": published,
        "history": all_versions if history else [],
        "uploaders": _uploader_names(db, user, all_versions) if history else {},
        "publishable": {
            v.id for v in all_versions if lifecycle.may_publish_version(user, document, v.id)
        }
        if history
        else set(),
        "can_edit": versions.can_edit(user, document),
        "doc_categories": categories.categories_of(db, [document.id])[document.id],
        "all_categories": categories.all_categories(db)
        if versions.can_edit(user, document)
        else [],
        "max_mb": settings.max_upload_mb,
        "duplicates": api.visible_duplicates(db, user, shown.sha256, exclude_version_id=shown.id),
        "done": request.query_params.get("done"),
        "busy": _busy(shown),
        **_ocr_context(request, user, document),
        # The text is not (fully) searchable unless processing finished with every page read.
        "not_searchable": shown.processing_status != DONE,
        "actions": lifecycle.available_actions(user, document),
        "may_delete": deletion.may_delete(user) and history,
        "error": error,
        "error_values": error_values or {},
    }
    return _render(request, "documents/detail.html", context, status)


@router.get("/{document_id}", include_in_schema=False)
def document_detail(request: Request, db: Db, user: AnyUser, document_id: str) -> Response:
    return _detail(request, db, user, _visible(db, user, document_id))


@router.post("/{document_id}/lifecycle", include_in_schema=False)
def document_lifecycle(
    request: Request,
    db: Db,
    user: AnyUser,
    document_id: str,
    action: Annotated[str, Form(max_length=20)] = "",
    expected: Annotated[str, Form(max_length=20)] = "",
    version: Annotated[str, Form(max_length=40)] = "",
) -> Response:
    """Publish, unpublish, archive, restore, or publish a chosen version (lifecycle.py has the
    permission table)."""
    key = _document_key(document_id)
    try:
        chosen = uuid.UUID(version) if version else None
    except ValueError:
        raise HTTPException(status_code=404) from None
    try:
        transition = lifecycle.apply(
            db,
            user,
            key,
            action,
            expected_status=expected,
            ip=client_ip(request),
            version_id=chosen,
        )
        db.commit()
    except lifecycle.NotVisible:
        db.rollback()
        raise HTTPException(status_code=404) from None
    except lifecycle.LifecycleError as exc:
        db.rollback()
        document = _visible(db, user, document_id)
        return _detail(request, db, user, document, error=exc.message, status=exc.status_code)
    published = (lifecycle.PUBLISH, lifecycle.PUBLISH_VERSION)
    if transition.action in published and transition.version_id is not None:
        request.app.state.events.publish(
            DOCUMENT_PUBLISHED,
            {"document_id": str(transition.document_id), "version_id": str(transition.version_id)},
        )
    return RedirectResponse(f"/documents/{key}?done={transition.action}", status_code=303)


@router.post("/{document_id}/versions", include_in_schema=False)
async def upload_version(request: Request, db: Db, user: AnyUser, document_id: str) -> Response:
    """ "Wgraj nową wersję": one file (field "file") and an optional note (versions.py)."""
    key = _document_key(document_id)
    settings = request.app.state.settings
    max_bytes = settings.max_upload_mb * MB

    def error(message: str, status: int, **values: Any) -> Response:
        db.rollback()
        document = _visible(db, user, document_id)
        return _detail(
            request, db, user, document, error=message, error_values=values, status=status
        )

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes + MULTIPART_OVERHEAD:
        return error(N_("The file is larger than the allowed size."), 413)
    try:
        form = await request.form(max_files=1, max_fields=5)
    except StarletteHTTPException:
        return error(N_("Choose one file for the new version."), 422)
    file = form.get("file")
    note = str(form.get("note") or "")
    if not isinstance(file, UploadFile) or not file.filename:
        return error(N_("Choose a file to upload."), 422)
    raw_name = file.filename
    storage = get_storage(request.app.state)
    storage.cleanup_incoming()
    try:
        received = await upload.receive(_chunks(file), storage, max_bytes)
    except upload.UploadTooLarge as exc:
        return error(exc.message, 413)
    finally:
        await file.close()

    def save() -> Response:
        try:
            document = versions.locked_document(db, user, key)
            versions.check_new_version(db, user, document, received.sha256)
            filename, _kind = upload.check(received, raw_name)
            if [d for d in api.visible_duplicates(db, user, received.sha256) if d.id != key]:
                db.rollback()
                store = batches.BatchStore(settings.storage_dir)
                batch_id = store.new_id()
                os.replace(received.path, store.held_path(batch_id, 0))
                row = {
                    "name": filename,
                    "status": batches.HELD,
                    "sha256": received.sha256,
                    "size": received.size,
                    "title": "",
                    "target": str(key),
                    "note": note[: versions.MAX_NOTE],
                }
                store.save(batch_id, user.id, [row])
                return _redirect(request, f"/documents?batch={batch_id}")
            new = versions.create_version(
                db,
                storage,
                received,
                user=user,
                document_id=key,
                raw_filename=raw_name,
                note=note,
                preview_auto=request.app.state.settings.preview_auto,
                ip=client_ip(request),
            )
            db.commit()
        except versions.NotVisible:
            received.path.unlink(missing_ok=True)
            db.rollback()
            raise HTTPException(status_code=404) from None
        except (versions.VersionError, UnsupportedFile) as exc:
            received.path.unlink(missing_ok=True)
            status = getattr(exc, "status_code", 422)
            return error(exc.message, status, **_values(exc))
        except Exception as exc:
            received.path.unlink(missing_ok=True)
            db.rollback()
            log.error("upload of a new version failed: %s", type(exc).__name__)
            return error(SAVE_FAILED, 500)
        _announce(request, {"document_id": str(key), "version_id": str(new.version.id)})
        return _redirect(request, f"/documents/{key}?done=version_uploaded")

    return await run_in_threadpool(save)


@router.post("/{document_id}/metadata", include_in_schema=False)
def edit_metadata(
    request: Request,
    db: Db,
    user: AnyUser,
    document_id: str,
    title: Annotated[str, Form(max_length=2000)] = "",
    description: Annotated[str, Form(max_length=10000)] = "",
    category: Annotated[list[str] | None, Form()] = None,
    categories_form: Annotated[str, Form(max_length=1)] = "",
) -> Response:
    """Title, description and categories (versions.py and categories.py: who may, audit). The
    form marks itself with categories_form=1, so "no category ticked" is told apart from a form
    without the category fields (no category exists yet)."""
    key = _document_key(document_id)
    ip = client_ip(request)
    try:
        changed = versions.edit_metadata(db, user, key, title=title, description=description, ip=ip)
        categories_changed = False
        if categories_form == "1":
            chosen = [_document_key(value) for value in category or []]
            categories_changed = bool(categories.set_for_document(db, user, key, chosen, ip=ip))
        db.commit()
    except versions.NotVisible:
        db.rollback()
        raise HTTPException(status_code=404) from None
    except categories.CategoryError as exc:
        db.rollback()
        document = _visible(db, user, document_id)
        return _detail(
            request, db, user, document, error=exc.message, error_values=dict(exc.params),
            status=exc.status_code,
        )  # fmt: skip
    except versions.VersionError as exc:
        db.rollback()
        document = _visible(db, user, document_id)
        return _detail(
            request,
            db,
            user,
            document,
            error=exc.message,
            error_values=_values(exc),
            status=exc.status_code,
        )
    if changed:  # categories are not in the search index: only title and description
        request.app.state.events.publish(DOCUMENT_METADATA_CHANGED, {"document_id": str(key)})
    if changed or categories_changed:
        return RedirectResponse(f"/documents/{key}?done=metadata", status_code=303)
    return RedirectResponse(f"/documents/{key}?done=metadata_unchanged", status_code=303)


@router.get("/{document_id}/versions/{version_id}/download", include_in_schema=False)
def version_download(
    request: Request, db: Db, user: AnyUser, document_id: str, version_id: str
) -> Response:
    return _download(request, db, user, document_id, _document_key(version_id))


@router.get("/{document_id}/download", include_in_schema=False)
def document_download(request: Request, db: Db, user: AnyUser, document_id: str) -> Response:
    return _download(request, db, user, document_id, None)


def _download(
    request: Request, db: Db, user: CurrentUser, document_id: str, version_id: uuid.UUID | None
) -> Response:
    key = _document_key(document_id)
    try:
        prepared = download.prepare(
            db,
            user,
            key,
            storage_dir=request.app.state.settings.storage_dir,
            ip=client_ip(request),
            version_id=version_id,
        )
    except download.OriginalMissing:
        raise HTTPException(status_code=500) from None
    if prepared is None:
        raise HTTPException(status_code=404)
    db.commit()  # the audit entry exists before the first byte is sent
    headers = dict(prepared.headers, **{"content-length": str(prepared.size)})
    return StreamingResponse(
        download.read_chunks(prepared.path),
        media_type="application/octet-stream",
        headers=headers,
    )


@router.get("/{document_id}/status", include_in_schema=False)
def document_status(request: Request, db: Db, user: AnyUser, document_id: str) -> Response:
    document = _visible(db, user, document_id)
    shown, _all = _shown(db, user, document)
    context = {
        "document": document,
        "version": shown,
        "busy": _busy(shown),
        "polled": request.headers.get("hx-request") == "true",
        **_ocr_context(request, user, document),
    }
    return _render(request, "documents/_status.html", context)


# --- hard deletion (Phase 5 stage C, ADR-038) ----------------------------------------------

Deleter = Annotated[CurrentUser, Depends(require_permission(deletion.PERMISSION))]
DELETE_GONE = "/documents?done=gone"


def _version_delete_page(
    request: Request,
    db: Db,
    user: CurrentUser,
    document: api.Document,
    version_id: uuid.UUID,
    *,
    error: deletion.DeletionError | None = None,
    reason: str = "",
    status: int = 200,
) -> Response:
    all_versions = api.versions_of(db, document)
    version = next((v for v in all_versions if v.id == version_id), None)
    if version is None:
        raise HTTPException(status_code=404)
    published_now = (
        version.id == document.published_version_id and document.status == api.STATUS_PUBLISHED
    )
    context = {
        "document": document,
        "version": version,
        "only_version": len(all_versions) == 1,
        "published_now": published_now,
        "can_publish_other": lifecycle.may(user, document, lifecycle.PUBLISH_VERSION),
        "others": [v for v in all_versions if v.id != version.id],
        "reasons": deletion.REASONS,
        "reason": reason if reason in deletion.REASONS else request.query_params.get("reason", ""),
        "error": error,
    }
    return _render(request, "documents/delete_version.html", context, status)


@router.get("/{document_id}/versions/{version_id}/delete", include_in_schema=False)
def version_delete_confirm(
    request: Request, db: Db, user: Deleter, document_id: str, version_id: str
) -> Response:
    document = _visible(db, user, document_id)
    return _version_delete_page(request, db, user, document, _document_key(version_id))


@router.post("/{document_id}/versions/{version_id}/delete", include_in_schema=False)
def version_delete(
    request: Request,
    db: Db,
    user: Deleter,
    document_id: str,
    version_id: str,
    confirm: Annotated[str, Form(max_length=20)] = "",
    reason: Annotated[str, Form(max_length=20)] = "",
    publish_instead: Annotated[str, Form(max_length=40)] = "",
) -> Response:
    key, vkey = _document_key(document_id), _document_key(version_id)
    instead = None
    if publish_instead:
        try:
            instead = uuid.UUID(publish_instead)
        except ValueError:
            instead = None
    try:
        result = deletion.delete_version(
            db, user, key, vkey, confirm=confirm, reason=reason, publish_instead=instead,
            ip=client_ip(request),
        )  # fmt: skip
        db.commit()
    except deletion.Gone:
        db.rollback()  # a double click, or deleted by someone else: the result is the same
        try:
            _visible(db, user, document_id)
        except HTTPException:
            return RedirectResponse(DELETE_GONE, status_code=303)
        return RedirectResponse(f"/documents/{key}?done=version_gone", status_code=303)
    except deletion.DeletionError as exc:
        db.rollback()
        document = _visible(db, user, document_id)
        return _version_delete_page(
            request, db, user, document, vkey, error=exc, reason=reason, status=exc.status_code
        )
    deletion.purge(db, get_storage(request.app.state), result.storage_keys)
    events = request.app.state.events
    events.publish(DOCUMENT_VERSION_DELETED, {"document_id": str(key), "version_id": str(vkey)})
    if result.published_instead is not None:
        events.publish(
            DOCUMENT_PUBLISHED,
            {"document_id": str(key), "version_id": str(result.published_instead)},
        )
    return RedirectResponse(f"/documents/{key}?done=version_deleted", status_code=303)


def _document_delete_page(
    request: Request,
    db: Db,
    document: api.Document,
    *,
    error: deletion.DeletionError | None = None,
    reason: str = "",
    status: int = 200,
) -> Response:
    context = {
        "document": document,
        "versions": api.versions_of(db, document),
        "short_id": deletion.short_id(document.id),
        "reasons": deletion.REASONS,
        "reason": reason if reason in deletion.REASONS else request.query_params.get("reason", ""),
        "error": error,
    }
    return _render(request, "documents/delete_document.html", context, status)


@router.get("/{document_id}/delete", include_in_schema=False)
def document_delete_confirm(request: Request, db: Db, user: Deleter, document_id: str) -> Response:
    return _document_delete_page(request, db, _visible(db, user, document_id))


@router.post("/{document_id}/delete", include_in_schema=False)
def document_delete(
    request: Request,
    db: Db,
    user: Deleter,
    document_id: str,
    confirm: Annotated[str, Form(max_length=60)] = "",
    reason: Annotated[str, Form(max_length=20)] = "",
) -> Response:
    key = _document_key(document_id)
    try:
        result = deletion.delete_document(
            db, user, key, confirm=confirm, reason=reason, ip=client_ip(request)
        )
        db.commit()
    except deletion.Gone:
        db.rollback()  # a double click, or deleted by someone else
        return RedirectResponse(DELETE_GONE, status_code=303)
    except deletion.DeletionError as exc:
        db.rollback()
        document = _visible(db, user, document_id)
        return _document_delete_page(
            request, db, document, error=exc, reason=reason, status=exc.status_code
        )
    deletion.purge(db, get_storage(request.app.state), result.storage_keys)
    return RedirectResponse("/documents?done=deleted", status_code=303)


# --- page previews of PDF versions (Phase 5 stage D, ADR-039) --------------------------------

PREVIEW_HEADERS = {
    "x-content-type-options": "nosniff",
    "content-security-policy": "default-src 'none'; sandbox",
    "cache-control": "private, no-store",
}


def _previewed(
    db: Db, user: CurrentUser, document_id: str, version_id: str
) -> tuple[api.Document, api.Version]:
    """The document and a version of it this user may open: the same rule as the download
    (visibility in SQL; another version than the current one only with the history)."""
    document = _visible(db, user, document_id)
    version = db.get(api.Version, _document_key(version_id))
    if (
        version is None
        or version.document_id != document.id
        or not versions.version_allowed(user, document, version)
    ):
        raise HTTPException(status_code=404)
    return document, version


@router.get("/{document_id}/versions/{version_id}/preview", include_in_schema=False)
def version_preview(
    request: Request,
    db: Db,
    user: AnyUser,
    document_id: str,
    version_id: str,
    page: str = "",
) -> Response:
    """The preview page. Opening it (no `page` parameter: the link on the document page) is
    audited once as document.preview; moving between pages (links with `page`) is not."""
    document, version = _previewed(db, user, document_id, version_id)
    if version.kind != "pdf":
        raise HTTPException(status_code=404)
    ready = version.preview_status == "ready" and bool(version.preview_pages)
    number = 1
    if page:
        try:
            number = int(page)
        except ValueError:
            number = 1
    number = min(max(1, number), version.preview_pages or 1)
    if not page and ready:
        record(
            db,
            "document.preview",
            Actor(user.id, user.username),
            entity_type="document",
            entity_id=document.id,
            ip=client_ip(request),
            details={"version_id": str(version.id), "version_no": version.version_no},
        )
        db.commit()
        log.info("document preview opened: document=%s version=%s", document.id, version.id)
    context = {
        "document": document,
        "version": version,
        "ready": ready,
        "number": number,
        "is_current": version.id == document.current_version_id(),
        "auto": request.app.state.settings.preview_auto,
    }
    response = _render(request, "documents/preview.html", context)
    response.headers["cache-control"] = "private, no-store"
    return response


@router.get("/{document_id}/versions/{version_id}/preview/{number}", include_in_schema=False)
def version_preview_page(
    request: Request, db: Db, user: AnyUser, document_id: str, version_id: str, number: int
) -> Response:
    """One page image (WebP). Not audited (the opening of the preview is)."""
    _document, version = _previewed(db, user, document_id, version_id)
    if version.preview_status != "ready" or not 1 <= number <= (version.preview_pages or 0):
        raise HTTPException(status_code=404)
    path = get_storage(request.app.state).preview_page(version.storage_key, number)
    if not path.is_file():
        log.error("preview page missing: version=%s page=%s", version.id, number)
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="image/webp", headers=PREVIEW_HEADERS)
