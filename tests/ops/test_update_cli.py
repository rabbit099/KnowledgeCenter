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

pytestmark = pytest.mark.skipif(
    None in (shutil.which("flock"), shutil.which("docker"), shutil.which("git")),
    reason="update.sh needs flock, git and the docker command; run in CI",
)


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
    return {
        "UPDATE_LOG": str(r["logs"] / "update.log"),
        "BW_LOCK_DIR": str(r["tmp"]),
        "UPDATE_ALLOW_UNRELEASED": "1",  # the release directory of these tests is no release
    }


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


# --- the release files must be exactly the release (exit 18, decided 2026-12-17) ------------


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A small git repository shaped like a release (current scripts), tagged v9.9.9."""
    repo = tmp_path / "srv"
    (repo / "scripts" / "lib").mkdir(parents=True)
    for rel in (
        "scripts/update.sh",
        "scripts/backup.sh",
        "scripts/lib/ops.sh",
        "scripts/offline_bundle.sh",
    ):
        shutil.copy2(ROOT / rel, repo / rel)
    (repo / "docker-compose.yml").write_text("services:\n  db:\n    image: example.invalid/db:x\n")
    (repo / ".env.example").write_text("APP_VERSION=0.1.0\n")
    (repo / ".gitignore").write_text(".env\n/logs/\nsecrets/\n")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "r")
    git(repo, "tag", "v9.9.9")
    (repo / ".env").write_text("APP_VERSION=9.9.8\n")
    return repo


def run_release(repo: Path, version: str, tmp: Path) -> subprocess.CompletedProcess[str]:
    return run(
        repo / "scripts" / "update.sh",
        version,
        "--dry-run",
        "--project",
        "bw-ops-ut-none",
        env={"BW_LOCK_DIR": str(tmp), "UPDATE_LOG": str(tmp / "u.log")},
    )


def test_a_checkout_at_the_tag_passes_the_release_check(checkout: Path, tmp_path: Path) -> None:
    (checkout / "logs").mkdir()
    (checkout / "logs" / "update.log").write_text("x\n")
    (checkout / "secrets").mkdir()
    result = run_release(checkout, "9.9.9", tmp_path)
    assert result.returncode != 18, result.stdout + result.stderr


def test_a_checkout_at_another_tag_is_refused(checkout: Path, tmp_path: Path) -> None:
    result = run_release(checkout, "9.9.10", tmp_path)
    assert result.returncode == 18
    assert "not at tag v9.9.10" in result.stderr
    assert "git checkout v9.9.10" in result.stderr


@pytest.mark.parametrize("change", ["modified", "untracked"])
def test_local_changes_are_refused(checkout: Path, tmp_path: Path, change: str) -> None:
    if change == "modified":
        (checkout / "docker-compose.yml").write_text("services: {}\n")
    else:
        (checkout / "scripts" / "local-tweak.sh").write_text("echo\n")
    result = run_release(checkout, "9.9.9", tmp_path)
    assert result.returncode == 18
    assert "1 local change(s)" in result.stderr


@pytest.fixture
def unpacked(checkout: Path, tmp_path: Path) -> Path:
    """The release files of offline_bundle.sh --files-only, unpacked like on an offline server."""
    out = tmp_path / "bundle"
    subprocess.run(
        [
            "bash",
            str(checkout / "scripts" / "offline_bundle.sh"),
            "--files-only",
            "9.9.9",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert (out / "baza-wiedzy-release-9.9.9.tar.gz.sha256").exists()
    target = tmp_path / "offline"
    target.mkdir()
    subprocess.run(
        ["tar", "-xzf", str(out / "baza-wiedzy-release-9.9.9.tar.gz"), "-C", str(target)],
        check=True,
    )
    tree = target / "baza-wiedzy-9.9.9"
    assert (tree / "RELEASE").read_text().startswith("9.9.9 ")
    (tree / ".env").write_text("APP_VERSION=9.9.8\n")
    (tree / "logs").mkdir()
    (tree / "secrets").mkdir()
    (tree / "secrets" / "key.pem").write_text("synthetic\n")
    return tree


def test_unpacked_release_files_pass(unpacked: Path, tmp_path: Path) -> None:
    result = run_release(unpacked, "9.9.9", tmp_path)
    assert result.returncode != 18, result.stdout + result.stderr


@pytest.mark.parametrize("change", ["version", "modified", "extra"])
def test_unpacked_release_files_that_differ_are_refused(
    unpacked: Path, tmp_path: Path, change: str
) -> None:
    version = "9.9.9"
    if change == "version":
        version = "9.9.10"
    elif change == "modified":
        (unpacked / "docker-compose.yml").write_text("services: {}\n")
    else:
        (unpacked / "scripts" / "old-release-leftover.sh").write_text("echo\n")
    result = run_release(unpacked, version, tmp_path)
    assert result.returncode == 18, result.stdout + result.stderr


def test_a_plain_copy_is_refused(checkout: Path, tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    shutil.copytree(checkout, copy, ignore=shutil.ignore_patterns(".git"))
    result = run_release(copy, "9.9.9", tmp_path)
    assert result.returncode == 18
    assert "neither a git checkout" in result.stderr


def offline_update_commands() -> str:
    """The commands of the offline update in deployment-operations.md (EN), without
    sha256sum/docker load (first line) and update.sh (last line); comments stripped."""
    doc = (ROOT / "docs" / "en" / "deployment-operations.md").read_text()
    block = doc.split("Update on an offline server", 1)[1].split("```", 2)[1]
    lines = [line.split("  #", 1)[0].rstrip() for line in block.strip().splitlines()]
    assert lines[0] == "cd /srv/baza-wiedzy" and lines[-1].startswith("SKIP_PULL=1")
    return "\n".join(lines[2:-1]) + "\n"


def test_the_documented_offline_update_replaces_the_release_files(
    checkout: Path, unpacked: Path, tmp_path: Path
) -> None:
    """The commands of deployment-operations.md, Offline server, from 9.9.9 to 9.9.10 (a file
    removed, one added): afterwards update.sh accepts the tree; .env, logs/, secrets/ stay."""
    (checkout / "scripts" / "offline_bundle.sh").rename(checkout / "scripts" / "bundle.sh")
    (checkout / "NEW-IN-9.9.10.txt").write_text("new\n")
    git(checkout, "add", "-A")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "n")
    git(checkout, "tag", "v9.9.10")
    out = tmp_path / "bundle2"
    subprocess.run(
        ["bash", str(checkout / "scripts" / "bundle.sh"), "--files-only", "9.9.10", str(out)],
        capture_output=True,
        check=True,
    )
    archive = out / "baza-wiedzy-release-9.9.10.tar.gz"
    script = "set -euo pipefail\n" + offline_update_commands().replace(
        "/media/bundle/baza-wiedzy-release-X.Y.Z.tar.gz", str(archive)
    )
    subprocess.run(["bash", "-c", script], cwd=unpacked, check=True)
    assert (unpacked / "logs" / "releases" / "9.9.9" / "docker-compose.yml").exists()
    assert (unpacked / "secrets" / "key.pem").exists() and (unpacked / ".env").exists()
    assert not (unpacked / "scripts" / "offline_bundle.sh").exists()
    result = run_release(unpacked, "9.9.10", tmp_path)
    assert result.returncode != 18, result.stdout + result.stderr
