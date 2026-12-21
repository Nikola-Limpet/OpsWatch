import os
import shutil
import subprocess

import pytest

from opswatch.cli import execute, parser


@pytest.mark.parametrize(
    ("installer", "name", "command"),
    [
        ("install-scan-db-timer", "opswatch-scan-db", "scan-db"),
        ("install-service", "opswatch", "run"),
        ("install-repair-service", "opswatch-repairs", "repair-worker"),
        ("install-review-service", "opswatch-reviews", "review-worker"),
        ("install-cloud-service", "opswatch-cloud-bridge", "cloud-bridge"),
    ],
)
async def test_services_escape_paths_without_starting_or_overwriting(
    tmp_path, monkeypatch, installer, name, command
):
    cfg = tmp_path / "with space and 75%" / 'cost $USER "example".yaml'
    cfg.parent.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("PATH", '/opt/with space/75%/a"b\\c:' + os.defpath)
    args = parser().parse_args(["--config", str(cfg), installer])
    await execute(args, None, None)
    unit = tmp_path / ".config/systemd/user" / f"{name}.service"
    text = unit.read_text()
    assert unit.stat().st_mode & 0o777 == 0o600
    assert 'Environment="PATH=' in text and r"/opt/with space/75%%/a\"b\\c:" in text
    assert f"WorkingDirectory={tmp_path}/with space and 75%%\n" in text
    assert r'cost $$USER \"example\".yaml" ' + command + "\n" in text
    units = [str(unit)]
    if command == "scan-db":
        timer = unit.with_suffix(".timer")
        assert timer.stat().st_mode & 0o777 == 0o600
        assert "Type=oneshot" in text
        assert "Restart=" not in text
        assert "OnCalendar=daily" in timer.read_text()
        assert "Persistent=true" in timer.read_text()
        units.append(str(timer))
    if shutil.which("systemd-analyze"):
        checked = subprocess.run(
            ["systemd-analyze", "--user", "verify", *units], capture_output=True, text=True
        )
        assert checked.returncode == 0, checked.stderr
        assert "Invalid environment assignment" not in checked.stderr
    with pytest.raises(ValueError, match="already exists"):
        await execute(args, None, None)
    assert unit.read_text() == text


async def test_service_refuses_multiline_path_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("PATH", "/bin\nRestart=always")
    with pytest.raises(ValueError, match="control characters"):
        await execute(parser().parse_args(["install-review-service"]), None, None)
    assert not list(tmp_path.rglob("*.service"))


async def test_existing_scan_timer_preserved_without_orphan_service(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    timer = tmp_path / ".config/systemd/user/opswatch-scan-db.timer"
    timer.parent.mkdir(parents=True)
    timer.write_text("existing")
    args = parser().parse_args(["install-scan-db-timer"])
    with pytest.raises(ValueError, match="timer already exists"):
        await execute(args, None, None)
    assert timer.read_text() == "existing"
    assert not timer.with_suffix(".service").exists()
