"""Schedule and log rotation (Phase 6 stage E): scripts/install_schedule.sh renders systemd
units and the logrotate rule; they are verified with systemd-analyze and logrotate -d when
those tools exist (otherwise a structural lint, below). Nothing is installed on the machine:
the units go to a temporary directory and systemctl is never called."""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install_schedule.sh"
TEMPLATES = ROOT / "scripts" / "systemd"
JOBS = ("backup", "storage-cleanup", "metrics", "restore-drill")
SYSTEMD = shutil.which("systemd-analyze") is not None


def install(
    tmp: Path, *args: str, env: dict[str, str] | None = None, script: Path = INSTALL
) -> subprocess.CompletedProcess[str]:
    base = {
        k: v for k, v in os.environ.items() if not k.startswith(("SCHEDULE_", "RESTORE_DRILL_"))
    }
    return subprocess.run(
        [
            "bash",
            str(script),
            "--env-file",
            str(ROOT / ".env.example"),
            "--unit-dir",
            str(tmp / "units"),
            "--logrotate-dir",
            str(tmp / "logrotate"),
            "--log-dir",
            str(tmp / "logs"),
            "--no-systemctl",
            *args,
        ],
        env={**base, **(env or {})},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def files(tmp: Path) -> list[str]:
    return sorted(p.name for p in (tmp / "units").glob("*")) if (tmp / "units").exists() else []


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    result = install(tmp_path, "--dry-run", "--with-restore-drill")
    assert result.returncode == 0, result.stderr
    assert "9 change(s) planned" in result.stdout
    assert list(tmp_path.iterdir()) == []  # no units, no logrotate rule, no log directory


def test_install_is_idempotent_and_the_drill_is_optional(tmp_path: Path) -> None:
    drill = {"RESTORE_DRILL_IDENTITY": str(ROOT / "pyproject.toml")}  # any readable file
    first = install(tmp_path, "--with-restore-drill", env=drill)
    assert first.returncode == 0, first.stderr
    assert files(tmp_path) == sorted(
        f"baza-wiedzy-{j}.{k}" for j in JOBS for k in ("service", "timer")
    )
    again = install(tmp_path, "--with-restore-drill", env=drill)
    assert "0 change(s)" in again.stdout
    without = install(tmp_path)
    assert without.returncode == 0 and "restore-drill" not in " ".join(files(tmp_path))
    gone = subprocess.run(
        [
            "bash",
            str(INSTALL),
            "--uninstall",
            "--unit-dir",
            str(tmp_path / "units"),
            "--logrotate-dir",
            str(tmp_path / "logrotate"),
            "--no-systemctl",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gone.returncode == 0 and files(tmp_path) == []
    assert not (tmp_path / "logrotate" / "baza-wiedzy").exists()


def test_the_drill_needs_its_key(tmp_path: Path) -> None:
    result = install(
        tmp_path, "--with-restore-drill", env={"RESTORE_DRILL_IDENTITY": "/nonexistent/key"}
    )
    assert result.returncode == 2
    assert "drill key" in result.stderr and files(tmp_path) == []


def test_times_come_from_the_env_and_appear_in_the_timer(tmp_path: Path) -> None:
    result = install(tmp_path, env={"SCHEDULE_BACKUP": "*-*-* 01:05:00"})
    assert result.returncode == 0, result.stderr
    timer = (tmp_path / "units" / "baza-wiedzy-backup.timer").read_text()
    assert "OnCalendar=*-*-* 01:05:00" in timer and "Persistent=true" in timer


@pytest.mark.skipif(not SYSTEMD, reason="systemd-analyze not installed (lint below instead)")
def test_an_invalid_time_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    result = install(tmp_path, env={"SCHEDULE_BACKUP": "02:61"})
    assert result.returncode == 3 and files(tmp_path) == []


@pytest.mark.skipif(not SYSTEMD, reason="systemd-analyze not installed (lint below instead)")
def test_a_broken_unit_is_refused(tmp_path: Path) -> None:
    copy = tmp_path / "srv"
    shutil.copytree(ROOT / "scripts", copy / "scripts")
    shutil.copytree(ROOT / "docs", copy / "docs")
    service = copy / "scripts" / "systemd" / "backup.service.in"
    service.write_text(service.read_text().replace("Type=oneshot", "Type=sometimes"))
    result = install(tmp_path, script=copy / "scripts" / "install_schedule.sh")
    assert result.returncode == 3, result.stdout + result.stderr
    assert files(tmp_path) == []


def test_units_lint() -> None:
    """Structure of every template (runs everywhere, also without systemd)."""
    known = {
        "Unit": {"Description", "Documentation", "Requires", "After"},
        "Service": {
            "Type",
            "WorkingDirectory",
            "ExecStart",
            "StandardOutput",
            "StandardError",
            "TimeoutStartSec",
            "Nice",
            "IOSchedulingClass",
        },
        "Timer": {"OnCalendar", "Persistent", "AccuracySec"},
        "Install": {"WantedBy"},
    }
    for job in JOBS:
        for kind, sections in (
            ("service", ("Unit", "Service")),
            ("timer", ("Unit", "Timer", "Install")),
        ):
            text = (TEMPLATES / f"{job}.{kind}.in").read_text()
            parser = configparser.ConfigParser(strict=True, interpolation=None)
            parser.optionxform = str  # type: ignore[assignment,method-assign]
            parser.read_string(text)
            assert tuple(parser.sections()) == sections, (job, kind)
            for section in sections:
                assert set(parser[section]) <= known[section], (job, kind, set(parser[section]))
            if kind == "service":
                assert parser["Service"]["Type"] == "oneshot"
                assert parser["Service"]["ExecStart"].startswith("@DIR@/scripts/")
                script = parser["Service"]["ExecStart"].split()[0].replace("@DIR@/", "")
                assert os.access(ROOT / script, os.X_OK), script
            else:
                assert parser["Timer"]["OnCalendar"] == "@ON_CALENDAR@"
    # the drill and the metrics never catch up after a reboot (a restore at 9:00 is not wanted)
    assert "Persistent=false" in (TEMPLATES / "restore-drill.timer.in").read_text()


def test_units_and_the_logrotate_rule_use_the_log_directory(tmp_path: Path) -> None:
    assert install(tmp_path).returncode == 0
    logs = tmp_path / "logs"
    assert (
        f"append:{logs}/backup.log" in (tmp_path / "units/baza-wiedzy-backup.service").read_text()
    )
    rule = (tmp_path / "logrotate" / "baza-wiedzy").read_text()
    assert f"{logs}/*.log {{" in rule and "    weekly\n" in rule
    default = subprocess.run(
        ["bash", str(INSTALL), "--dry-run", "--env-file", str(ROOT / ".env.example")],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert default.returncode == 0  # an installation gives no --log-dir: <installation>/logs
    assert 'LOG_DIR="$PROJECT_DIR/logs"' in INSTALL.read_text()


@pytest.mark.skipif(
    shutil.which("logrotate") is None,
    reason="logrotate not installed (the rule's text is checked by the test above)",
)
def test_the_logrotate_rule_parses(tmp_path: Path) -> None:
    assert install(tmp_path).returncode == 0
    (tmp_path / "logs" / "backup.log").write_text("synthetic line\n")  # not empty: notifempty
    result = subprocess.run(
        [
            "logrotate",
            "-d",
            "-s",
            str(tmp_path / "state"),
            str(tmp_path / "logrotate" / "baza-wiedzy"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    # logrotate 3.21 (Ubuntu 24.04, CI) prints two spaces before "weekly", 3.22 prints one.
    output = " ".join((result.stdout + result.stderr).split())
    assert f"rotating pattern: {tmp_path}/logs/*.log weekly" in output
    assert f"considering log {tmp_path}/logs/backup.log" in output and "error:" not in output


def test_cron_example_lines() -> None:
    for line in (TEMPLATES / "cron.example").read_text().splitlines():
        if not line or line.startswith("#") or re.match(r"^[A-Z]+=", line):
            continue
        fields = line.split(None, 6)
        assert len(fields) == 7 and fields[5] == "root", line
        assert "scripts/" in fields[6], line


def test_every_service_rotates_its_docker_log() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    for name, service in compose["services"].items():
        logging = service.get("logging", {})
        assert logging.get("driver") == "json-file", name
        assert logging["options"]["max-size"] and logging["options"]["max-file"], name
