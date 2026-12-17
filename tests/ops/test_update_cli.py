"""scripts/update.sh and rollback.sh without a running stack (Phase 6 stage C, ADR-043):
arguments, the env file against .env.example by NAME (never values), the shared lock.
The update itself is `make update-test`. Synthetic values only."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UPDATE = ROOT / "scripts" / "update.sh"
ROLLBACK = ROOT / "scripts" / "rollback.sh"

pytestmark = pytest.mark.skipif(shutil.which("flock") is None, reason="flock is needed")


def docker_answers() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


def run(
    script: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("UPDATE_", "BW_"))}
    return subprocess.run(
        ["bash", str(script), *args],
        env={**base, **(env or {})},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def release(tmp_path: Path) -> dict[str, Path]:
    """A release directory (Compose file, .env.example) and an env file missing a variable."""
    rel = tmp_path / "release"
    rel.mkdir()
    (rel / "docker-compose.yml").write_text("services:\n  db:\n    image: example.invalid/db:x\n")
    (rel / ".env.example").write_text(
        "APP_VERSION=0.1.0\nSECRET_KEY=change-me\nNEW_REQUIRED_SETTING=1\n#OPTIONAL_ONE=2\n"
    )
    env = tmp_path / "test.env"
    env.write_text("APP_VERSION=0.6.0\nSECRET_KEY=synthetic-secret-value-0123\nOLD_SETTING=x\n")
    logs = tmp_path / "logs"
    return {"compose": rel / "docker-compose.yml", "env": env, "logs": logs, "tmp": tmp_path}


def common(r: dict[str, Path]) -> list[str]:
    return [
        "--env-file",
        str(r["env"]),
        "--compose-file",
        str(r["compose"]),
        "--project",
        "bw-ops-ut-none",
    ]


def env_of(r: dict[str, Path]) -> dict[str, str]:
    return {"UPDATE_LOG": str(r["logs"] / "update.log"), "BW_LOCK_DIR": str(r["tmp"])}


@pytest.mark.parametrize(
    "argv",
    [[], ["--no-such-option", "1.0.0"], ["1.0.0", "2.0.0"], ["v1.0.0;rm"], ["--project"]],
)
def test_usage_errors_exit_2(argv: list[str], release: dict[str, Path]) -> None:
    result = run(UPDATE, *argv, env=env_of(release))
    assert result.returncode == 2, result.stdout + result.stderr


def test_the_release_files_are_required(release: dict[str, Path]) -> None:
    (release["compose"].parent / ".env.example").unlink()
    result = run(UPDATE, "1.0.0", *common(release), env=env_of(release))
    assert result.returncode == 2
    assert "git checkout v1.0.0" in result.stderr


@pytest.mark.skipif(not docker_answers(), reason="Docker is needed (docker info)")
def test_missing_variables_are_named_never_their_values(release: dict[str, Path]) -> None:
    result = run(UPDATE, "1.0.0", *common(release), env=env_of(release))
    out = result.stdout + result.stderr
    assert result.returncode == 11, out
    assert "NEW_REQUIRED_SETTING" in out
    assert "OPTIONAL_ONE" not in out  # commented out in .env.example: optional
    assert "synthetic-secret-value" not in out
    log = (release["logs"] / "update.log").read_text()
    assert "NEW_REQUIRED_SETTING" in log and "synthetic-secret-value" not in log
    assert release["env"].read_text().startswith("APP_VERSION=0.6.0")  # nothing changed


@pytest.mark.skipif(not docker_answers(), reason="Docker is needed (docker info)")
def test_the_dry_run_writes_no_log(release: dict[str, Path]) -> None:
    result = run(UPDATE, "1.0.0", "--dry-run", *common(release), env=env_of(release))
    assert result.returncode == 11
    assert not release["logs"].exists()


def test_a_held_lock_refuses_with_5(release: dict[str, Path]) -> None:
    lock = release["tmp"] / "baza-wiedzy-ops-bw-ops-ut-none.lock"
    with subprocess.Popen(["flock", str(lock), "sleep", "10"]) as holder:
        try:
            for _ in range(50):
                if lock.exists():
                    break
                subprocess.run(["sleep", "0.1"], check=True)
            result = run(UPDATE, "1.0.0", *common(release), env=env_of(release))
            assert result.returncode == 5, result.stdout + result.stderr
            back = run(ROLLBACK, "0.6.0", *common(release), env=env_of(release))
            assert back.returncode == 5, back.stdout + back.stderr
        finally:
            holder.kill()


def test_rollback_needs_a_version_or_update_previous(release: dict[str, Path]) -> None:
    result = run(ROLLBACK, "--env-file", str(release["env"]), env=env_of(release))
    assert result.returncode == 2
    assert "update.previous" in result.stderr
