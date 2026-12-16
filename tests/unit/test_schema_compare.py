"""`baza-wiedzy schema-compare` (restore.sh, ADR-041): revisions of a backup against the
migrations of this code, without a database."""

from __future__ import annotations

import pytest

from baza_wiedzy.cli import main


def compare(capsys: pytest.CaptureFixture[str], *revisions: str) -> str:
    assert main(["schema-compare", *revisions]) == 0
    first, heads = capsys.readouterr().out.splitlines()[:2]
    assert heads.startswith("code heads: ")
    return first


def test_schema_compare(capsys: pytest.CaptureFixture[str]) -> None:
    main(["schema-compare", "core_0001"])
    heads = capsys.readouterr().out.splitlines()[1].removeprefix("code heads: ").split()
    # The rows of alembic_version: an ancestor reached through depends_on is not stored.
    stored = [h for h in heads if not h.startswith("ingestion_")]
    assert compare(capsys, *heads) == "same"
    assert compare(capsys, *stored) == "same"
    assert compare(capsys, "core_0001") == "older"
    assert compare(capsys, *heads, "core_9999") == "newer"
