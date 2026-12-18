"""scripts/restore.sh and restore_drill.sh against a stand-in for docker: the messages when the
image of a release is missing, broken or older than the commands restore.sh uses, and which
release a drill runs. The restore itself is `make restore-test`. Synthetic values only."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RESTORE = ROOT / "scripts" / "restore.sh"
DRILL = ROOT / "scripts" / "restore_drill.sh"

pytestmark = pytest.mark.skipif(shutil.which("flock") is None, reason="restore.sh needs flock")

# FAKE_IMAGES: images "on this machine". FAKE_PYTHON / FAKE_CLI: what a container answers.
DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1" in
    info) [ "${2:-}" = -f ] && echo /; exit 0 ;;
    image)
        image="${!#}"
        case " $FAKE_IMAGES " in *" $image "*) ;; *) exit 1 ;; esac
        case "$*" in *RepoDigests*) echo ;; *"{{.Id}}"*) echo "sha256:synthetic-db" ;; esac
        exit 0 ;;
    volume) [ "$2" = inspect ] && exit 1; exit 0 ;;
    run)
        case "$*" in
            *"--entrypoint python"*)
                case "$FAKE_PYTHON" in
                    broken) printf 'Traceback\nImportError: synthetic reason\n' >&2; exit 1 ;;
                    *) echo "$FAKE_PYTHON"; echo "code heads: core_0003" ;;
                esac ;;
            *schema-compare*)
                [ "$FAKE_CLI" = old ] || exit 0
                echo "baza-wiedzy: error: argument COMMAND: invalid choice" >&2; exit 2 ;;
        esac
        exit 0 ;;
    compose) case "$*" in *pull*) echo "denied" >&2; exit 1 ;; esac; exit 0 ;;
esac
exit 0
"""


@pytest.fixture
def setup(tmp_path: Path) -> dict[str, Path]:
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in (("docker", DOCKER), ("age", "#!/bin/sh\nexit 0\n")):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    backup = tmp_path / "backups" / "2026-01-02_030405"
    backup.mkdir(parents=True)
    for name in ("db.dump.age", "files.tar.age"):
        (backup / name).write_text("age-encryption.org/v1 synthetic\n")
    (backup / "manifest.json").write_text(
        '{\n  "app_version": "0.6.0",\n  "created_at": "2026-01-02T03:04:05Z",\n'
        '  "schema_revisions": ["core_0003"],\n  "db_image_id": "sha256:synthetic-db",\n'
        '  "db_repo_digest": "",\n  "documents": 7,\n  "versions": 7,\n  "files": 7\n}\n'
    )
    sums = "".join(
        f"{hashlib.sha256((backup / n).read_bytes()).hexdigest()}  {n}\n"
        for n in ("db.dump.age", "files.tar.age", "manifest.json")
    )
    (backup / "SHA256SUMS").write_text(sums)
    env = tmp_path / "test.env"
    env.write_text(
        "APP_VERSION=0.6.0\nIMAGE_PREFIX=example.invalid/kb\nSECRET_KEY=synthetic-secret\n"
    )
    return {"tmp": tmp_path, "tools": tools, "backup": backup, "env": env}


def run(setup: dict[str, Path], *argv: str, **fake: str) -> tuple[int, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("BACKUP_", "RESTORE_", "BW_"))}
    result = subprocess.run(
        ["bash", *argv, "--env-file", str(setup["env"]), "--project", "bw-ops-rt-none"],
        env={
            **base,
            "PATH": f"{setup['tools']}:{os.environ['PATH']}",
            "BW_LOCK_DIR": str(setup["tmp"]),
            "FAKE_LOG": str(setup["tmp"] / "docker.log"),
            "FAKE_IMAGES": "example.invalid/kb-app:0.6.0 example.invalid/kb-db:0.6.0",
            "FAKE_PYTHON": "same",
            "FAKE_CLI": "new",
            **fake,
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    out = result.stdout + result.stderr
    assert "synthetic-secret" not in out
    return result.returncode, out


def restore(setup: dict[str, Path], **fake: str) -> tuple[int, str]:
    return run(setup, str(RESTORE), str(setup["backup"]), "--dry-run", **fake)


def test_a_release_without_restore_commands_is_restored(setup: dict[str, Path]) -> None:
    code, out = restore(setup, FAKE_CLI="old")
    assert code == 0, out
    assert "release 0.6.0 has no commands for a restore" in out
    code, out = restore(setup)
    assert code == 0 and "has no commands" not in out


def test_a_broken_image_says_which_image_and_why(setup: dict[str, Path]) -> None:
    code, out = restore(setup, FAKE_PYTHON="broken")
    assert code == 1
    assert "from image example.invalid/kb-app:0.6.0: ImportError: synthetic reason" in out
    assert "docker run --rm --entrypoint python example.invalid/kb-app:0.6.0" in out


def test_a_missing_image_says_which_image_and_what_to_do(setup: dict[str, Path]) -> None:
    code, out = restore(setup, FAKE_IMAGES="example.invalid/kb-app:0.6.0")
    assert code == 1
    assert "image example.invalid/kb-db:0.6.0 is not on this machine" in out
    assert "docker login ghcr.io" in out and "baza-wiedzy-images-0.6.0.tar" in out


@pytest.mark.parametrize("schema", ["older", "newer"])
def test_another_schema_names_the_release_to_use(setup: dict[str, Path], schema: str) -> None:
    code, out = restore(setup, FAKE_PYTHON=schema)
    assert code == 10
    assert "APP_VERSION=0.6.0" in out


def test_the_drill_runs_the_release_of_the_backup(setup: dict[str, Path]) -> None:
    """Right after an update the newest backup is from the previous release."""
    key = setup["tmp"] / "drill.key"
    key.write_text("synthetic\n")
    backups = setup["backup"].parent
    (backups / "status.json").write_text(
        '{\n  "last_exit_code": 0,\n  "last_success_epoch": 1767323045,\n'
        '  "last_success_dir": "2026-01-02_030405"\n}\n'
    )
    setup["env"].write_text(setup["env"].read_text().replace("0.6.0", "0.9.9"))
    code, out = run(
        setup, str(DRILL), "--dry-run",
        BACKUP_DIR=str(backups), RESTORE_DRILL_IDENTITY=str(key),
        RESTORE_DRILL_STATUS=str(setup["tmp"] / "drill.json"), RESTORE_DRILL_MIN_FREE_MB="1",
    )  # fmt: skip
    assert code == 0, out
    assert "2026-01-02_030405 of release 0.6.0" in out
