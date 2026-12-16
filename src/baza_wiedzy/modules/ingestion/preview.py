"""Page previews of PDF versions in the worker (Phase 5 stage D, ADR-039).

One job per version (actor ingestion.render_preview, queue "preview"). The pages are rendered
by preview_child.py in a child process with a time and memory limit (sandbox.py) into a
temporary directory on the storage volume; the result is checked (count, WebP signature, size)
and installed by documents (`finish_preview`, under the lock of the version row).

Every problem of the file ends the job with a state the user sees, never with an error of the
worker and never with a retry that would hold the queue: password protected -> "skipped";
damaged, crash, out of memory, a page of unusable size or too large, time limit -> "failed".
A version deleted meanwhile (stage C) ends as SKIPPED, nothing is installed. Logs carry the
version ID and outcome only, never a title or a file name.
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from baza_wiedzy.core.runtime import Runtime
from baza_wiedzy.core.web.i18n import N_
from baza_wiedzy.modules.documents.services import api as documents
from baza_wiedzy.modules.ingestion import preview_child, sandbox
from baza_wiedzy.modules.ingestion.pipeline import Outcome, workdir_root

log = logging.getLogger(__name__)
previews = documents.previews

ENCRYPTED = N_("The PDF is password protected; download it to read it.")
DAMAGED = N_("The PDF could not be rendered (damaged or unusual file); download it to read it.")
TOO_BIG = N_("Rendering the PDF needs more memory or time than allowed; download it to read it.")
BAD_PAGE = N_("A page of the PDF has an unusable size; download it to read it.")
INTERNAL = N_("The preview could not be prepared because of an internal error.")
WEBP = (b"RIFF", b"WEBP")


def render(rt: Runtime, version_id: uuid.UUID) -> Outcome:
    settings = rt.settings
    with rt.session_factory() as db:
        job = previews.claim(db, version_id)
    if job is None:  # deleted, not a PDF, or done by another attempt
        return Outcome.SKIPPED
    started = time.monotonic()
    workdir = Path(
        tempfile.mkdtemp(prefix=f"preview-{version_id.hex[:8]}-", dir=workdir_root(settings))
    )
    pages_dir = workdir / "pages"
    pages_dir.mkdir()
    try:
        source = documents.original_path(settings.storage_dir, job.storage_key)
        if not source.is_file():
            return _ended(rt, version_id, previews.FAILED, DAMAGED, "original missing")
        try:
            finished = sandbox.run(
                sandbox.python_child(
                    "baza_wiedzy.modules.ingestion.preview_child",
                    str(source),
                    str(pages_dir),
                    str(settings.preview_max_pages),
                ),
                workdir=workdir,
                timeout=settings.preview_timeout_seconds,
                memory_mb=settings.preview_memory_mb,
            )
        except sandbox.IsolationTimeout:
            return _ended(rt, version_id, previews.FAILED, TOO_BIG, "time limit")
        code = finished.returncode
        if code == preview_child.ENCRYPTED:
            return _ended(rt, version_id, previews.SKIPPED, ENCRYPTED, "password protected")
        if code == preview_child.NO_MEMORY or finished.killed_by_signal is not None:
            return _ended(rt, version_id, previews.FAILED, TOO_BIG, "memory or crash")
        if code in (preview_child.BAD_PAGE, preview_child.PAGE_TOO_LARGE):
            return _ended(rt, version_id, previews.FAILED, BAD_PAGE, f"page limit {code}")
        if code != preview_child.OK:
            return _ended(rt, version_id, previews.FAILED, DAMAGED, f"damaged {code}")
        total, rendered = _checked(pages_dir)
        with rt.session_factory.begin() as db:
            installed = documents.finish_preview(
                db,
                settings.storage_dir,
                version_id,
                pages_dir,
                pages=rendered,
                truncated=total > rendered,
            )
        if not installed:
            log.info(
                "preview: result discarded (deleted or done meanwhile): version=%s", version_id
            )
            return Outcome.SKIPPED
        log.info(
            "preview: done version=%s pages=%s of=%s seconds=%.1f",
            version_id,
            rendered,
            total,
            time.monotonic() - started,
        )
        return Outcome.DONE
    except _Invalid as exc:
        return _ended(rt, version_id, previews.FAILED, DAMAGED, f"invalid output {exc}")
    except Exception as exc:
        if not _exists(rt, version_id):
            log.info("preview: version deleted meanwhile, dropped: version=%s", version_id)
            return Outcome.SKIPPED
        log.error("preview: unexpected error version=%s error=%s", version_id, type(exc).__name__)
        return _ended(rt, version_id, previews.FAILED, INTERNAL, "internal")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


class _Invalid(Exception):
    pass


def _checked(pages_dir: Path) -> tuple[int, int]:
    """(pages of the file, pages rendered); the output must be exactly what the child promised:
    the result file, `rendered` WebP files with the expected names and sizes, nothing else."""
    result_file = pages_dir / "result.json"
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
        total, rendered = int(result["total"]), int(result["rendered"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _Invalid("result") from exc
    result_file.unlink()
    expected = {preview_child.PAGE_NAME.format(n) for n in range(1, rendered + 1)}
    present = {p.name for p in pages_dir.iterdir()}
    if rendered < 1 or present != expected or total < rendered:
        raise _Invalid("files")
    for name in expected:
        path = pages_dir / name
        with path.open("rb") as handle:
            head = handle.read(12)
        if head[:4] != WEBP[0] or head[8:12] != WEBP[1]:
            raise _Invalid("signature")
        if path.stat().st_size > preview_child.MAX_PAGE_BYTES:
            raise _Invalid("size")
    return total, rendered


def _ended(rt: Runtime, version_id: uuid.UUID, status: str, message: str, why: str) -> Outcome:
    with rt.session_factory.begin() as db:
        changed = previews.fail(db, version_id, status=status, message=message)
    if not changed:
        log.info("preview: version deleted or done meanwhile: version=%s", version_id)
        return Outcome.SKIPPED
    log.info("preview: %s version=%s reason=%s", status, version_id, why)
    return Outcome.FAILED


def _exists(rt: Runtime, version_id: uuid.UUID) -> bool:
    try:
        with rt.session_factory() as db:
            return documents.version_exists(db, version_id)
    except Exception:
        return True
