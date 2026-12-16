"""scripts/backup.sh without a running stack (Phase 6 stage A, ADR-041): arguments and
configuration, the retention rule, verification of a backup directory and the status file.
The backup itself against a running stack is part of `make smoke`.

Synthetic data only; age keys are generated per test. Needs bash, GNU coreutils, flock and
age (Debian/Ubuntu: apt-get install age); without age the tests are skipped.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "backup.sh"
AGE = shutil.which("age")
AGE_KEYGEN = shutil.which("age-keygen")

pytestmark = pytest.mark.skipif(
    AGE is None or AGE_KEYGEN is None or shutil.which("flock") is None,
    reason="age and flock are needed (apt-get install age); run in CI",
)


def run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("BACKUP_")}
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env={**base, **(env or {})},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def keys(tmp_path: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for name in ("admin", "spare"):
        key = tmp_path / f"{name}.key"
        subprocess.run([str(AGE_KEYGEN), "-o", str(key)], check=True, capture_output=True)
        out[name] = key
    public = [
        subprocess.run(
            [str(AGE_KEYGEN), "-y", str(out[n])], check=True, capture_output=True, text=True
        ).stdout.strip()
        for n in ("admin", "spare")
    ]
    recipients = tmp_path / "recipients.txt"
    recipients.write_text("\n".join(public) + "\n")
    out["recipients"] = recipients
    out["one"] = tmp_path / "one.txt"
    out["one"].write_text(public[0] + "\n")
    out["twice"] = tmp_path / "twice.txt"
    out["twice"].write_text(f"{public[0]}\n{public[0]}\n")
    return out


@pytest.fixture
def env(tmp_path: Path, keys: dict[str, Path]) -> dict[str, str]:
    env_file = tmp_path / "test.env"
    env_file.write_text("APP_VERSION=0.7.0\nAPP_DB_PASSWORD=synthetic-secret-value-0123\n")
    return {
        "BACKUP_DIR": str(tmp_path / "backups"),
        "BACKUP_AGE_RECIPIENTS": str(keys["recipients"]),
        "ENV_FILE_PATH": str(env_file),
    }


def args(env: dict[str, str], *extra: str) -> list[str]:
    return [*extra, "--env-file", env["ENV_FILE_PATH"], "--project", "bw-ops-test-none"]


# --- arguments and configuration ---------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--no-such-option"],
        ["verify"],
        ["verify", "--identity", "x"],
        ["status", "--dry-run"],
        ["verify", "/nonexistent-backup-dir"],
        ["--env-file"],
    ],
)
def test_usage_errors_exit_2(argv: list[str], env: dict[str, str]) -> None:
    result = run(*argv, env=env)
    assert result.returncode == 2, result.stderr


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"BACKUP_DIR": "relative/dir"}, "absolute path"),
        ({"BACKUP_DIR": str(ROOT / "backups")}, "inside the project"),
        ({"BACKUP_KEEP_DAILY": "seven"}, "whole number"),
        (
            {"BACKUP_KEEP_DAILY": "0", "BACKUP_KEEP_WEEKLY": "0", "BACKUP_KEEP_MONTHLY": "0"},
            "keeps no backup",
        ),
        ({"BACKUP_NICE": "25"}, "0-19"),
        ({"BACKUP_AGE_RECIPIENTS": "/nonexistent/recipients.txt"}, "not readable"),
    ],
)
def test_configuration_errors_exit_2(
    override: dict[str, str], message: str, env: dict[str, str]
) -> None:
    result = run(*args(env), env={**env, **override})
    assert result.returncode == 2 and message in result.stderr, result.stderr
    assert not Path(env["BACKUP_DIR"]).exists()


@pytest.mark.parametrize("which", ["one", "twice"])
def test_two_different_recipients_are_required(
    which: str, env: dict[str, str], keys: dict[str, Path]
) -> None:
    result = run(*args(env), env={**env, "BACKUP_AGE_RECIPIENTS": str(keys[which])})
    assert result.returncode == 2 and "at least two age public keys" in result.stderr


def test_settings_come_from_the_env_file_and_secrets_are_never_printed(
    env: dict[str, str], tmp_path: Path
) -> None:
    env_file = Path(env["ENV_FILE_PATH"])
    env_file.write_text(
        env_file.read_text() + f'BACKUP_DIR="{tmp_path}/from-env-file"\nBACKUP_KEEP_DAILY=x\n'
    )
    without = {k: v for k, v in env.items() if k not in ("BACKUP_DIR",)}
    result = run(*args(env), env=without)
    assert result.returncode == 2 and "BACKUP_KEEP_DAILY must be a whole number" in result.stderr
    assert "synthetic-secret-value" not in result.stdout + result.stderr


def test_without_a_running_stack_the_backup_fails_cleanly(env: dict[str, str]) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI missing")
    result = run(*args(env), env=env)
    assert result.returncode == 1, result.stderr
    status = json.loads((Path(env["BACKUP_DIR"]) / "status.json").read_text())
    assert status["last_exit_code"] == 1 and status["last_success_at"] == ""
    assert "synthetic-secret-value" not in result.stdout + result.stderr


def test_dry_run_writes_nothing(env: dict[str, str]) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI missing")
    result = run(*args(env, "--dry-run"), env=env)
    assert result.returncode == 1  # no stack: refused before anything is written
    assert not Path(env["BACKUP_DIR"]).exists()


# --- retention ---------------------------------------------------------------------------------


def expected_keep(names: list[str], daily: int, weekly: int, monthly: int) -> set[str]:
    """An independent implementation of the rule in backup.sh."""
    keep: set[str] = set()
    seen: dict[str, set[object]] = {"d": set(), "w": set(), "m": set()}
    for name in sorted(names, reverse=True):
        day = dt.date.fromisoformat(name[:10])
        for kind, value, limit in (
            ("d", day, daily),
            ("w", day.isocalendar()[:2], weekly),
            ("m", (day.year, day.month), monthly),
        ):
            if value not in seen[kind]:
                if len(seen[kind]) < limit:
                    keep.add(name)
                seen[kind].add(value)
    return keep


NAMES = [
    "2026-12-16_021500",
    "2026-12-16_140000",  # a second backup the same day: only the newest of a day counts
    "2026-12-15_021500",
    "2026-12-14_021500",
    "2026-12-13_021500",
    "2026-12-07_021500",
    "2026-12-01_021500",
    "2026-11-23_021500",
    "2026-11-09_021500",
    "2026-10-05_021500",
    "2026-09-01_021500",
    "2026-07-01_021500",
    "2026-01-01_021500",
]


def make_backups(root: Path) -> None:
    for name in NAMES:
        (root / name).mkdir(parents=True)
        (root / name / "manifest.json").write_text("{}")
    (root / "not-a-backup").mkdir()
    old = root / ".partial-2026-12-10_021500"
    old.mkdir()
    os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    (root / ".partial-2026-12-16_150000").mkdir()  # a run in progress


def test_retention_keeps_daily_weekly_monthly(env: dict[str, str]) -> None:
    root = Path(env["BACKUP_DIR"])
    make_backups(root)
    rules = {"BACKUP_KEEP_DAILY": "3", "BACKUP_KEEP_WEEKLY": "2", "BACKUP_KEEP_MONTHLY": "4"}
    keep = expected_keep(NAMES, 3, 2, 4)
    assert "2026-12-16_021500" not in keep and "2026-12-16_140000" in keep

    dry = run("prune", "--dry-run", env={**env, **rules})
    assert dry.returncode == 0, dry.stderr
    assert {
        line.split()[1] for line in dry.stdout.splitlines() if line.strip().startswith("keep")
    } == keep
    assert "remove .partial-2026-12-10_021500 (interrupted)" in dry.stdout
    assert all((root / n).is_dir() for n in NAMES)  # dry run removes nothing

    done = run("prune", env={**env, **rules})
    assert done.returncode == 0, done.stderr
    left = {p.name for p in root.iterdir()}
    assert left == keep | {"not-a-backup", ".partial-2026-12-16_150000", ".lock"}


def test_default_retention_is_7_4_6(env: dict[str, str]) -> None:
    root = Path(env["BACKUP_DIR"])
    make_backups(root)
    assert run("prune", env=env).returncode == 0
    assert {p.name for p in root.iterdir() if p.name[0].isdigit()} == expected_keep(NAMES, 7, 4, 6)


# --- verify and status -------------------------------------------------------------------------


def make_backup_dir(root: Path, keys: dict[str, Path]) -> Path:
    backup = root / "2026-12-16_021500"
    backup.mkdir(parents=True)
    for name in ("db.dump.age", "files.tar.age"):
        subprocess.run(
            [str(AGE), "-R", str(keys["recipients"]), "-o", str(backup / name)],
            input=b"synthetic content",
            check=True,
        )
    (backup / "manifest.json").write_text('{\n  "files": 0\n}\n')
    sums = "".join(
        f"{hashlib.sha256((backup / n).read_bytes()).hexdigest()}  {n}\n"
        for n in ("db.dump.age", "files.tar.age", "manifest.json")
    )
    (backup / "SHA256SUMS").write_text(sums)
    return backup


def test_verify_checks_sums_and_encryption(env: dict[str, str], keys: dict[str, Path]) -> None:
    backup = make_backup_dir(Path(env["BACKUP_DIR"]), keys)
    ok = run("verify", str(backup), env=env)
    assert ok.returncode == 0 and "checksums OK" in ok.stdout, ok.stderr

    with (backup / "files.tar.age").open("ab") as f:
        f.write(b"x")
    assert run("verify", str(backup), env=env).returncode == 4

    plain = make_backup_dir(Path(env["BACKUP_DIR"]) / "plain", keys)
    (plain / "db.dump.age").write_bytes(b"PGDMP not encrypted")
    sums = (plain / "SHA256SUMS").read_text().splitlines()
    digest = hashlib.sha256(b"PGDMP not encrypted").hexdigest()
    (plain / "SHA256SUMS").write_text("\n".join([f"{digest}  db.dump.age", *sums[1:]]) + "\n")
    result = run("verify", str(plain), env=env)
    assert result.returncode == 4 and "not an age file" in result.stdout

    (plain / "manifest.json").unlink()
    assert run("verify", str(plain), env=env).returncode == 4


def test_status_for_monitoring(env: dict[str, str]) -> None:
    missing = run("status", env=env)
    assert missing.returncode == 1 and "no backup has run yet" in missing.stderr
    root = Path(env["BACKUP_DIR"])
    root.mkdir()
    epoch = int(time.time()) - 3600
    (root / "status.json").write_text(
        '{\n  "last_exit_code": 0,\n'
        f'  "last_success_epoch": {epoch},\n  "remote": "ok",\n  "app_version": "0.7.0"\n}}\n'
    )
    age = run("status", "--age-seconds", env=env)
    assert age.returncode == 0 and 3590 <= int(age.stdout) <= 3700
    assert json.loads(run("status", env=env).stdout)["remote"] == "ok"


def test_prune_refuses_while_a_backup_holds_the_lock(env: dict[str, str]) -> None:
    root = Path(env["BACKUP_DIR"])
    root.mkdir()
    holder = subprocess.Popen(["flock", str(root / ".lock"), "sleep", "5"])
    try:
        time.sleep(0.5)
        result = run("prune", env=env)
        assert result.returncode == 5 and "running" in result.stderr
    finally:
        holder.kill()
        holder.wait()
