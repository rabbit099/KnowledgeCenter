"""The scripts under test write only to temporary directories, never into the repository: what a
test leaves there (logs/, for example) can hide a failure that CI, with a clean checkout, has."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _repository_untouched() -> Iterator[None]:
    before = {p.name for p in ROOT.iterdir()}
    yield
    new = {p.name for p in ROOT.iterdir()} - before
    assert not new, f"the test created in the repository: {sorted(new)}"
