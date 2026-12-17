"""rollback.sh's question (ADR-043): can an older release run on the current schema?"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from baza_wiedzy.cli import main
from baza_wiedzy.core.db.migrate import contract_revisions


@dataclass
class Rev:
    down_revision: str | None
    dependencies: tuple[str, ...] = ()
    module: Any = field(default_factory=SimpleNamespace)


class Script:
    """core_1 <- core_2 <- core_3 (contract) <- core_4; docs_1 depends on core_2."""

    def __init__(self) -> None:
        self.revs = {
            "core_1": Rev(None),
            "core_2": Rev("core_1"),
            "core_3": Rev("core_2", module=SimpleNamespace(contract=True)),
            "core_4": Rev("core_3"),
            "docs_1": Rev(None, ("core_2",)),
            "docs_2": Rev("docs_1"),
        }

    def get_revision(self, rev_id: str) -> Rev:
        return self.revs[rev_id]


def test_expand_only_revisions_allow_a_rollback() -> None:
    newer, contract = contract_revisions(Script(), ["core_2", "docs_2"], ["core_2", "docs_1"])  # type: ignore[arg-type]
    assert (newer, contract) == (["docs_2"], [])


def test_a_contract_revision_in_between_is_reported() -> None:
    newer, contract = contract_revisions(Script(), ["core_4", "docs_2"], ["core_2", "docs_1"])  # type: ignore[arg-type]
    assert newer == ["core_3", "core_4", "docs_2"]
    assert contract == ["core_3"]


def test_the_same_release_has_nothing_newer() -> None:
    assert contract_revisions(Script(), ["core_4"], ["core_4"]) == ([], [])  # type: ignore[arg-type]


def test_rollback_check_on_the_real_migrations(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schema-compare", "core_0001"]) == 0
    heads = capsys.readouterr().out.splitlines()[1].removeprefix("code heads: ").split()
    assert main(["rollback-check", *heads]) == 0
    assert "Revisions newer than the target: 0" in capsys.readouterr().out
    # Released migrations are expand-only: going back to the first core revision is allowed.
    assert main(["rollback-check", "core_0001"]) == 0
    out = capsys.readouterr().out
    assert "Contract migrations" not in out and "Revisions newer than the target: 0" not in out


def test_rollback_check_refuses_an_unknown_revision(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rollback-check", "core_9999"]) != 0
