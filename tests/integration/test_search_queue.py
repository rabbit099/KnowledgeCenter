"""The index refresh after a publication or a title edit has its own queue "search", consumed by
the same worker processes as "ingestion", and runs before extractions that are already waiting
(ADR-036): a bulk import must not delay a published version in search by minutes.

Real Redis (make test-db); one in-process Dramatiq worker with one thread, like one process of
the `worker` service (`--queues ingestion search`). Extraction is replaced by a short sleep, so
the test measures only the order in which the worker takes the messages.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import dramatiq
import pytest

from baza_wiedzy.core import runtime
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.queue import setup_broker
from baza_wiedzy.core.registry import load_registry
from baza_wiedzy.modules.ingestion import pipeline
from baza_wiedzy.modules.ingestion import tasks as ingestion_tasks
from baza_wiedzy.modules.search import indexer
from baza_wiedzy.modules.search import tasks as search_tasks

pytestmark = pytest.mark.integration

QUEUES = ("ingestion", "search")


@pytest.fixture
def rt(settings: Settings) -> Iterator[runtime.Runtime]:
    current = runtime.build(settings, load_registry(settings.enabled_modules))
    runtime.install(current)
    yield current
    runtime.install(None)
    current.close()


@pytest.fixture
def broker(rt: runtime.Runtime) -> Iterator[dramatiq.Broker]:
    current = setup_broker(rt.settings, rt.registry)
    for queue in QUEUES:  # nothing left over from other tests
        current.flush(queue)
    yield current
    for queue in QUEUES:
        current.flush(queue)
    current.close()


def test_refresh_runs_before_a_backlog_of_extractions(
    rt: runtime.Runtime, broker: dramatiq.Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def slow_extraction(_rt: Any, _version_id: uuid.UUID) -> None:
        time.sleep(0.2)
        order.append("extract")

    original = indexer.refresh_document

    def recorded_refresh(db: Any, document_id: uuid.UUID) -> int:
        order.append("refresh")
        return original(db, document_id)

    monkeypatch.setattr(pipeline, "process", slow_extraction)
    monkeypatch.setattr(indexer, "refresh_document", recorded_refresh)
    for _ in range(30):  # the backlog of a bulk import
        ingestion_tasks.process_version.send(str(uuid.uuid4()))
    search_tasks.refresh_document.send(str(uuid.uuid4()))  # an unknown document: a no-op

    worker = dramatiq.Worker(broker, queues=set(QUEUES), worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        deadline = time.monotonic() + 30
        while "refresh" not in order and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        worker.stop()
    assert "refresh" in order, order
    # At most the extractions taken before the refresh message was fetched (one running and
    # the prefetched ones), never the whole backlog of 30 (6 seconds).
    assert order.index("refresh") <= 2, order
