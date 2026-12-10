"""Dramatiq actor of the search module: bring the index of one document up to date (Phase 5,
ADR-036).

The web application publishes document.published (a version published, also an older one) and
document.metadata.changed (title or description edited) after its commit; the search handlers
only enqueue this actor, so the request never waits for indexing and the work runs in the
worker. Queue "search", consumed by the same `worker` processes as "ingestion"
(`--queues ingestion search`), with a priority above extraction: a message waits at most for
the extraction each process is running at that moment, never behind a backlog of uploads (a
bulk import, Phase 6). If the message is lost (Redis down), the worker start and `search-check`
find the published version missing or the metadata stale and fix it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

import dramatiq

log = logging.getLogger(__name__)
QUEUE = "search"
# Dramatiq runs the prefetched message with the lowest priority value first (default 0, the
# extraction actors); delayed retries use their ETA as priority and come later anyway.
PRIORITY = -10


@dramatiq.actor(
    actor_name="search.refresh_document", queue_name=QUEUE, priority=PRIORITY, max_retries=0
)
def refresh_document(document_id: str) -> None:
    from baza_wiedzy.core import runtime
    from baza_wiedzy.modules.search import indexer

    try:
        with runtime.current().session_factory.begin() as db:
            count = indexer.refresh_document(db, uuid.UUID(document_id))
        log.info("search: refreshed document=%s versions=%s", document_id, count)
    except Exception as exc:  # only the class: database messages may quote values
        log.error("search: refresh failed: document=%s error=%s", document_id, type(exc).__name__)


def enqueue_refresh(payload: Mapping[str, Any]) -> None:
    """Event handler (web application): enqueue, never fail the request."""
    try:
        refresh_document.send(str(payload["document_id"]))
    except Exception as exc:
        log.warning(
            "search: enqueue refresh failed: document=%s error=%s",
            payload.get("document_id"),
            type(exc).__name__,
        )
