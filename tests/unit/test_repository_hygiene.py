"""Repository rules that broke CI once (Phase 0): checked from the git index, not the disk."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _git_index_modes(pattern: str) -> dict[str, str]:
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    output = subprocess.run(
        ["git", "ls-files", "--stage", "--", pattern],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    modes: dict[str, str] = {}
    for line in output.splitlines():
        meta, _, path = line.partition("\t")
        modes[path] = meta.split()[0]
    return modes


EXECUTABLES = ("scripts/*.sh", "tests/ops/fake_tar/tar")


def test_shell_scripts_are_executable_in_git() -> None:
    # A script committed as 100644 runs locally (the disk keeps +x) but fails in CI with
    # "Permission denied". Happened twice in Phase 6 on WSL with core.fileMode=false (the index
    # ignores the disk's +x). Fix with: git update-index --chmod=+x <path>. Also a pre-commit
    # hook (.pre-commit-config.yaml), so it fails before the commit, not only in CI.
    modes: dict[str, str] = {}
    for pattern in EXECUTABLES:
        modes |= _git_index_modes(pattern)
    assert modes, "no scripts/*.sh found in the git index"
    wrong = {path: mode for path, mode in modes.items() if mode != "100755"}
    assert not wrong, f"not executable in git (expected 100755): {wrong}"


def test_new_shell_scripts_are_executable_on_disk() -> None:
    # Not yet in the index: they must carry +x on disk, so that `git add` records 100755
    # (with core.fileMode=true; with false, use git add --chmod=+x).
    tracked = set().union(*(_git_index_modes(p) for p in EXECUTABLES))
    on_disk = {
        str(path.relative_to(ROOT)) for pattern in EXECUTABLES for path in ROOT.glob(pattern)
    }
    wrong = sorted(p for p in on_disk - tracked if not (ROOT / p).stat().st_mode & 0o100)
    assert not wrong, f"not executable on disk (chmod +x): {wrong}"


def test_env_example_lists_every_setting() -> None:
    from baza_wiedzy.core.config import Settings

    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    listed = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", text, re.MULTILINE))
    # Built in docker-compose.yml from passwords that are listed.
    composed = {"DATABASE_URL", "REDIS_URL"}
    missing = sorted(f.upper() for f in Settings.model_fields if f.upper() not in listed | composed)
    assert not missing, f"add to .env.example: {missing}"


def test_worker_has_a_connection_for_the_job_and_one_for_event_handlers() -> None:
    """The outbox delivery holds a connection while handlers (search indexing) open another;
    with a pool of 1 the event is never delivered (found by make smoke, Phase 3)."""
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    env = compose["services"]["worker"]["environment"]
    assert int(env["DB_POOL_SIZE"]) + int(env["DB_MAX_OVERFLOW"]) >= 2


def test_production_compose_runs_ocr_worker_with_limits_and_a_healthcheck() -> None:
    """Release 0.5.0 (ADR-033): ocr-worker = the worker image, queue "ocr" only, own memory and
    CPU limits, internal network only, a healthcheck; worker consumes only "ingestion" and
    "search" (ADR-036)."""
    import yaml

    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    worker, ocr = services["worker"], services["ocr-worker"]
    assert ocr["image"] == worker["image"] and "-worker:" in ocr["image"]
    assert ocr["command"][-2:] == ["--queues", "ocr"]
    assert worker["command"][-4:] == ["--queues", "ingestion", "search", "preview"]
    assert ocr["networks"] == ["backend"]
    limits = ocr["deploy"]["resources"]["limits"]
    assert limits["memory"] == "${OCR_MEMORY_LIMIT:-2g}" and limits["cpus"] == "${OCR_CPUS:-2}"
    env = ocr["environment"]
    assert int(env["DB_POOL_SIZE"]) + int(env["DB_MAX_OVERFLOW"]) >= 2
    for service in (worker, ocr):
        assert service["healthcheck"]["test"] == ["CMD", "python", "-m", "baza_wiedzy.core.queue"]
        assert "storage:/data/storage" in service["volumes"]


def test_relevance_inputs_are_ignored_and_refused_inside_the_repository() -> None:
    """The repository is public: company documents and queries for `make relevance` never get
    in (Makefile refuses paths inside it; .gitignore is the second net)."""
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in (
        "/relevance/",
        "/trafnosc/",
        "/dokumenty-firmy/",
        "/zapytania*.txt",
        "/queries*.txt",
    ):
        assert pattern in ignored
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "is inside the repository, which is public" in makefile


def test_shell_scripts_never_pipe_into_grep_q() -> None:
    """Under `set -o pipefail`, `producer | grep -q` fails when grep stops at the first match and
    the producer gets SIGPIPE: a check reported missing although present, or a leak in a log not
    seen (found by make smoke, 0.5.0). Use `grep ... >/dev/null`, which reads the whole input."""
    offenders = [
        f"{path.name}:{number}"
        for path in sorted((ROOT / "scripts").glob("*.sh"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if not line.lstrip().startswith("#") and re.search(r"\|\s*grep\s+-[a-zA-Z]*q", line)
    ]
    assert not offenders, f"pipe into grep -q: {offenders}"
