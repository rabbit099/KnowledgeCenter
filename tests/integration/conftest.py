"""Integration tests: real PostgreSQL (docker/db image) and Redis, through `make test-db`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import redis

from baza_wiedzy.core.config import Settings


@pytest.fixture
def settings(migrated: Settings) -> Settings:
    return migrated


@pytest.fixture(autouse=True)
def empty_job_queues(test_settings: Settings) -> Iterator[None]:
    """Every test starts with empty Dramatiq queues.

    Once a test has bound the actors to Redis (`setup_broker` makes that broker global), later
    tests that upload or delete without a worker leave their jobs there (41 preview jobs after
    test_deletion), and the worker of a later test would work through them first. Only
    `dramatiq:*` keys are removed; the application's own keys (`bw:*`) are left alone.
    """
    client = redis.Redis.from_url(test_settings.redis_url)
    try:
        keys = list(client.scan_iter(match="dramatiq:*", count=500))
        if keys:
            client.delete(*keys)
    finally:
        client.close()
    yield
