import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml

from opswatch.config import Config, Target
from opswatch.dashboard import snapshot
from opswatch.formatting import status_message
from opswatch.health import MONITOR_TIMEOUT, health_report, health_text, monitor_status
from opswatch.ingest import application
from opswatch.service import Service
from opswatch.storage import Store
from opswatch.studio import studio_snapshot
from opswatch.types import Observation
from opswatch.verification_delay import (
    clear_verified,
    defer_verification,
    pending_verification,
    verification_problem,
)


@pytest.fixture
def workspace(tmp_path):
    target = Target(id="api", name="API", kind="http", url="https://app.example.invalid")
    config = Config(data_dir=str(tmp_path / "data"), targets=[target])
    store = Store(config.data_dir)
    store.set("heartbeat", time.time())
    for key in ("collector", "processing"):
        store.observe(Observation("api", key, "monitoring", True, "Connected"), config)
    yield config, store
    store.close()


def test_no_database_or_enabled_targets_does_not_create_a_workspace(tmp_path):
    config = Config(data_dir=str(tmp_path / "not-started"))
    report = health_report(config)
    assert report["status"] == "attention"
    assert report["monitor"] == "not_started"
    assert {"check": "targets", "status": "none_enabled"} in report["problems"]
    assert not Path(config.data_dir).exists()


@pytest.mark.parametrize(("one_shot", "wait"), [(True, 0), (False, 120)])
def test_dashboard_and_health_share_verification_grace_and_clearance(workspace, one_shot, wait):
    config, store = workspace
    root = store.directory
    defer_verification(root, one_shot=one_shot)
    if wait:
        fresh = snapshot(config)["monitor"]
        assert fresh["verification_deferred"] is False
        assert "verification_delay_seconds" not in fresh
        (marker,) = root.glob("verification-*.pending")
        since = time.time() - wait
        os.utime(marker, (since, since))
    delayed = snapshot(config)["monitor"]
    assert delayed["status"] == "running"
    assert delayed["verification_deferred"] is True
    assert wait <= delayed["verification_delay_seconds"] <= health_report(config)["problems"][0]["seconds"]
    clear_verified(root, pending_verification(root))
    restored = snapshot(config)["monitor"]
    assert restored["verification_deferred"] is False
    assert "verification_delay_seconds" not in restored


def test_verification_delay_preserves_first_failure_and_newer_checks(workspace):
    config, store = workspace
    root = store.directory
    defer_verification(root, one_shot=False)
    assert not health_report(config)["problems"]
    (marker,) = root.glob("verification-*.pending")
    began = time.time() - 123
    os.utime(marker, (began, began))
    assert verification_problem(root, began + 119) is None
    assert verification_problem(root, began + 121)["seconds"] == 121
    before = pending_verification(root)
    defer_verification(root, one_shot=False)
    defer_verification(root, one_shot=True)
    clear_verified(root, before)
    later = pending_verification(root)
    assert len(later) == 2
    assert later[marker.name].since_ns == before[marker.name].since_ns
    health = health_report(config)
    assert health["status"] == "attention"
    assert health["problems"][0]["seconds"] >= 123
    clear_verified(root, later)
    assert not health_report(config)["problems"]


def test_invalid_verification_marker_cannot_modify_a_link_target(workspace, caplog):
    config, store = workspace
    root = store.directory
    defer_verification(root, one_shot=True)
    previous = pending_verification(root)
    (marker,) = root.glob("verification-*.pending")
    other = root / "private-marker"
    other.write_text("private-data")
    marker.unlink()
    marker.symlink_to(other)
    assert pending_verification(root) == {}
    assert health_report(config)["problems"] == [{"check": "verification", "status": "unknown"}]
    monitor = snapshot(config)["monitor"]
    assert monitor["verification_deferred"] is None
    assert "verification_delay_seconds" not in monitor
    assert str(other) not in json.dumps(monitor)
    defer_verification(root, one_shot=True)
    clear_verified(root, previous)
    assert marker.is_symlink()
    assert other.read_text() == "private-data"
    assert "private-marker" not in caplog.text
    assert "private-data" not in caplog.text


async def test_next_one_shot_check_settles_previous_delay_only_after_a_full_pass(workspace):
    config, store = workspace
    defer_verification(store.directory, one_shot=True)
    async with httpx.AsyncClient() as client:
        service = Service(config, store, client)
        service.collector.collect = AsyncMock(return_value=([], []))
        service._verify = Mock(wraps=service._verify)
        await service.cycle(all_targets=True)
        assert service._verify.call_args_list[0].args == ("api",)
        assert service._verify.call_args_list[1].args == ()
        service.collector.collect.assert_awaited_once()
        assert not pending_verification(store.directory)
        assert health_report(config)["status"] == "ok"


def test_unreachable_telegram_setup_is_an_independent_health_problem(workspace):
    config, store = workspace
    store.set("telegram_unavailable", True)
    assert health_report(config)["status"] == "ok"
    config.telegram.enabled = True
    assert health_report(config)["problems"] == [{"check": "telegram", "status": "unavailable"}]
    config.telegram.mode = "hermes"
    assert health_report(config)["status"] == "ok"
    config.telegram.mode = "standalone"
    store.set("telegram_unavailable", False)
    assert health_report(config)["status"] == "ok"


def test_monitor_health_is_read_only_and_independent_of_application_outages(workspace):
    config, store = workspace
    config.targets.append(Target(id="off", name="Off", enabled=False, kind="logfile", log_path="x"))
    store.observe(Observation("api", "http", "availability", False, "Private error", immediate=True), config)
    store.observe(Observation("off", "collector", "monitoring", False, "Disabled"), config)
    before = list(store.db.iterdump())
    assert health_report(config) == {
        "status": "ok",
        "monitor": "running",
        "enabled_targets": 1,
        "problems": [],
    }
    assert list(store.db.iterdump()) == before


@pytest.mark.parametrize(
    "age,status,expected",
    [
        (None, "queued", "missing"),
        (75, "running", "stale"),
        (-15, "queued", "stale"),
        (75, "succeeded", None),
        (2, "running", None),
        (2, "queued", None),
    ],
)
def test_health_reports_unattended_studio_work_without_reading_prompts(workspace, age, status, expected):
    config, store = workspace
    if age is not None:
        store.set("studio_heartbeat", time.time() - age)
    with store.db:
        store.db.execute("CREATE TABLE studio_jobs(status TEXT, document TEXT)")
        # A budget wait is healthy while the worker is still polling.
        store.db.execute(
            "INSERT INTO studio_jobs VALUES (?,?)",
            (status, json.dumps({"wait_reason": "hourly_limit", "private": "private prompt"})),
        )
        store.db.execute("INSERT INTO studio_jobs VALUES ('failed','{}')")
    before = list(store.db.iterdump())
    report = health_report(config)
    assert list(store.db.iterdump()) == before
    assert "private prompt" not in json.dumps(report)
    if expected:
        assert report["status"] == "attention"
        assert report["problems"] == [{"check": "studio_heartbeat", "status": expected, "count": 1}]
    else:
        assert report["status"] == "ok"


@pytest.mark.parametrize("age,expected", [(0, "running"), (180, "running"), (181, "stale"), (-1, "stale")])
def test_monitor_window_and_clock_skew(age, expected):
    assert monitor_status(1000 - age, 1000) == expected


@pytest.mark.parametrize("age", [MONITOR_TIMEOUT + 1, -60])
async def test_slow_targets_cannot_hide_a_stopped_monitor_or_future_clock(workspace, age):
    config, store = workspace
    config.targets[0].interval_seconds = 86400
    last = time.time() - age
    store.set("heartbeat", last)
    assert health_report(config)["monitor"] == "stale"
    data = snapshot(config)
    assert data["monitor"]["status"] == "stale"
    assert data["services"][0]["status"] == "stale"
    assert all(check["stale"] for check in data["services"][0]["checks"])
    assert "STALE" in status_message(store.checks(), config, last)
    assert studio_snapshot(config)["context"]["monitor"]["status"] == "stale"
    async with httpx.AsyncClient() as backend:
        transport = httpx.ASGITransport(app=application(Service(config, store, backend)))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/healthz")).status_code == 503


async def test_one_shot_does_not_refresh_the_daemon_heartbeat(workspace, monkeypatch):
    config, store = workspace
    store.set("heartbeat", 123)
    mock = httpx.MockTransport(lambda request: httpx.Response(200))
    async with httpx.AsyncClient(transport=mock) as client:
        service = Service(config, store, client)
        await service.cycle(all_targets=True)
        assert store.get("heartbeat") == 123
        assert "STALE" in status_message(store.checks(), config, 123)
        assert "OK" in status_message(store.checks(), config, one_shot=True)
        assert status_message(store.checks(), config, 123).startswith("<b>OpsWatch status</b>")

        async def stop_after_cycle():
            await Service.cycle(service)
            service.stopped.set()

        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)
        monkeypatch.setattr(service, "cycle", stop_after_cycle)
        await service.run()
    assert health_report(config)["status"] == "ok"


def test_missing_stale_and_failed_coverage_are_actionable_and_private(workspace):
    config, store = workspace
    config.targets.append(Target(id="site", name="Site", kind="vercel", project="site", logs=True))
    store.observe(Observation("api", "collector", "monitoring", True, "Old"), config, now=time.time() - 211)
    store.observe(Observation("api", "processing", "monitoring", False, "Private detail"), config)
    store.observe(Observation("site", "runtime-logs", "monitoring", False, "Private detail"), config)
    report = health_report(config)
    assert report["status"] == "attention"
    assert report["problems"] == [
        {"target": "api", "check": "collector", "status": "stale"},
        {"target": "api", "check": "processing", "status": "failed"},
        {"target": "site", "check": "collector", "status": "missing"},
        {"target": "site", "check": "processing", "status": "missing"},
        {"target": "site", "check": "runtime-logs", "status": "failed"},
    ]
    assert "Private" not in json.dumps(report)
    assert "api / collector" in health_text(report)
    assert "OK" not in status_message(store.checks(), config, store.get("heartbeat"))


def test_optional_services_and_delivery_backlog_follow_configuration(workspace):
    config, store = workspace
    store.observe(Observation("api", "http", "availability", False, "Down", immediate=True), config)
    row = store.pending()[0]
    store.retry(row["id"], "Private delivery detail")
    store.set("repair_heartbeat", time.time() - 62)
    assert health_report(config)["status"] == "ok"
    config.telegram.enabled = config.repair.enabled = True
    config.heartbeat_url_env = "TEST_HEARTBEAT"
    assert health_report(config)["problems"] == [
        {"check": "repair_heartbeat", "status": "stale"},
        {"check": "last_external_heartbeat", "status": "missing"},
        {"check": "telegram", "status": "delayed", "count": 1},
    ]
    store.delivered(row["id"])
    store.set("repair_heartbeat", time.time())
    store.set("last_external_heartbeat", time.time())
    assert health_report(config)["status"] == "ok"


async def test_failed_heartbeat_is_rate_limited_without_recording_success(workspace, monkeypatch, caplog):
    config, store = workspace
    config.heartbeat_url_env = "TEST_HEARTBEAT"
    monkeypatch.setenv("TEST_HEARTBEAT", "https://monitor.invalid/private-ping")
    requested = []

    def receive(request):
        requested.append(request.method)
        return httpx.Response(503 if len(requested) == 1 else 204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        service = Service(config, store, client)
        await service.external_heartbeat()
        await service.external_heartbeat()
        assert requested == ["GET"]
        assert "private-ping" not in caplog.text
        assert store.get("last_external_heartbeat") is None
        assert health_report(config)["status"] == "attention"
        store.set("last_external_heartbeat_attempt", time.time() - 61)
        await service.external_heartbeat()
        assert requested == ["GET", "GET"]
        assert health_report(config)["status"] == "ok"


def test_quiet_log_file_cursor_does_not_make_fresh_periodic_checks_stale(workspace):
    config, store = workspace
    config.targets = [Target(id="api", name="API", kind="logfile", log_path="example.log")]
    old = time.time() - 600
    store.observe(Observation("api", "file-cursor", "monitoring", True, "Read"), config, now=old)
    assert snapshot(config)["services"][0]["status"] == "healthy"
    assert "OK" in status_message(store.checks(), config, store.get("heartbeat"))
    store.observe(Observation("api", "collector", "monitoring", True, "Old"), config, now=old)
    assert "STALE" in status_message(store.checks(), config, store.get("heartbeat"))


def test_health_cli_exit_codes_and_json(workspace, tmp_path):
    config, store = workspace
    path = tmp_path / "test.yaml"
    path.write_text(yaml.safe_dump(config.model_dump()))

    def run():
        result = subprocess.run(
            [sys.executable, "-m", "opswatch", "--config", str(path), "health", "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert "private-value" not in result.stdout + result.stderr
        return result.returncode, json.loads(result.stdout)["status"]

    assert run() == (0, "ok")
    store.set("heartbeat", 123)
    assert run() == (1, "attention")
    path.write_text("unknown_setting: private-value")
    assert run() == (2, "unavailable")
    path.write_text(yaml.safe_dump({"data_dir": "invalid"}))
    (tmp_path / "invalid").mkdir()
    (tmp_path / "invalid" / "opswatch.sqlite3").write_text("private-value")
    assert run() == (2, "unavailable")


@pytest.mark.parametrize(
    "settings,key,healthy,expected",
    [
        ({"kind": "http", "url": "https://example.com"}, "http-probe", False, "failed"),
        ({"kind": "vercel", "project": "api", "logs": False}, "health-url", False, "failed"),
        ({"kind": "postgres", "dsn_env": "DB"}, "query-statistics", False, "failed"),
        (
            {"kind": "server", "ssh_host": "host", "units": ["app"], "logs": True},
            "log-coverage",
            False,
            "failed",
        ),
        ({"kind": "logfile", "log_path": "app.jsonl"}, "file-cursor", None, "unknown"),
    ],
)
def test_recorded_visibility_failures_are_reported(workspace, settings, key, healthy, expected):
    config, store = workspace
    config.targets = [Target(id="api", name="API", **settings)]
    store.observe(Observation("api", key, "monitoring", healthy, "Private detail"), config)
    assert health_report(config)["problems"] == [{"target": "api", "check": key, "status": expected}]
    assert snapshot(config)["services"][0]["status"] == ("warning" if healthy is False else "unknown")
    assert "OK" not in status_message(store.checks(), config, store.get("heartbeat"))


def test_http_transport_error_is_not_mistaken_for_a_blocked_probe(workspace):
    config, store = workspace
    store.observe(Observation("api", "http", "availability", False, "Offline"), config)
    store.observe(Observation("api", "http-probe", "monitoring", None, "No response"), config)
    assert health_report(config)["status"] == "ok"
    assert snapshot(config)["services"][0]["status"] == "warning"


def test_retired_periodic_checks_do_not_make_current_coverage_stale(workspace):
    config, store = workspace
    config.targets = [Target(id="api", name="API", kind="railway", service="app", project="p", logs=False)]
    for key in ("runtime-logs", "http-logs", "http-probe", "http-latency", "unit:old", "docker:old"):
        store.observe(Observation("api", key, "monitoring", True, "Old"), config, now=time.time() - 1000)
    assert health_report(config)["status"] == "ok"
    assert snapshot(config)["services"][0]["status"] == "healthy"
    assert "OK" in status_message(store.checks(), config, store.get("heartbeat"))
    assert len(store.checks()) == 8


@pytest.mark.parametrize(
    ("table", "status"),
    [
        ("pr_reviews", "reviewing"),
        ("repository_scans", "queued"),
        ("repository_scans", "preparing"),
        ("repository_scans", "scanning"),
    ],
)
def test_manual_reviews_and_scans_require_a_worker_without_discovery(workspace, table, status, monkeypatch):
    monkeypatch.setattr("opswatch.security_scan.database_updated", time.time)
    config, store = workspace
    with store.db as db:
        db.execute(f"CREATE TABLE {table}(status TEXT, report TEXT)")
        db.execute(f"INSERT INTO {table} VALUES (?,?)", (status, "private findings"))
    assert health_report(config)["problems"] == [{"check": "review_heartbeat", "status": "missing"}]
    store.set("review_heartbeat", time.time())
    assert health_report(config)["status"] == "ok"
    store.set("review_heartbeat", time.time() - 3600)
    assert health_report(config)["problems"] == [{"check": "review_heartbeat", "status": "stale"}]
    with store.db as db:
        db.execute(f"UPDATE {table} SET status='complete'")
    assert health_report(config)["status"] == "ok"


def test_health_checks_advisory_age_only_after_scan_use_and_watches_pending_deliveries(
    workspace, monkeypatch
):
    config, store = workspace
    monkeypatch.setattr("opswatch.security_scan.database_updated", lambda: None)
    with store.db as db:
        db.execute("CREATE TABLE repository_scans(status TEXT)")
        db.execute("CREATE TABLE pr_reviews(status TEXT,comment_status TEXT)")
    assert health_report(config)["status"] == "ok"
    with store.db as db:
        db.execute("INSERT INTO repository_scans VALUES('complete')")
        db.execute("INSERT INTO pr_reviews VALUES('passed','pending')")
    before = list(store.db.iterdump())
    assert health_report(config)["problems"] == [
        {"check": "review_heartbeat", "status": "missing"},
        {"check": "scan-db", "status": "missing"},
    ]
    monkeypatch.setattr("opswatch.security_scan.database_updated", lambda: time.time() - 49 * 3600)
    assert health_report(config)["problems"][-1] == {"check": "scan-db", "status": "stale"}
    assert list(store.db.iterdump()) == before


def test_bridge_missing_stale_and_failing_checks_are_local_and_sanitized(workspace, monkeypatch):
    config, store = workspace
    monkeypatch.setenv("OPSWATCH_RELAY_URL", "https://private.invalid")
    assert health_report(config)["problems"] == [{"check": "cloud_bridge", "status": "missing"}]
    monkeypatch.delenv("OPSWATCH_RELAY_URL")
    store.set("cloud_bridge_heartbeat", time.time() - 300)
    assert health_report(config)["problems"] == [{"check": "cloud_bridge", "status": "stale"}]
    store.set("cloud_bridge_heartbeat", time.time())
    store.set("cloud_bridge_last_error", {"code": "private-marker"})
    assert health_report(config)["problems"] == [{"check": "cloud_bridge", "status": "sync_failed"}]
    for reason in ("relay_access", "relay_login_redirect", "relay_unverified"):
        store.set("cloud_bridge_last_error", {"code": reason, "body": "private-marker"})
        assert health_report(config)["problems"] == [{"check": "cloud_bridge", "status": reason}]


def test_health_counts_failed_delivery_and_current_discovery_only(workspace):
    config, store = workspace
    store.set("auto_review_since", 42)
    store.set("review_heartbeat", time.time())
    store.set("auto_review_scan", {"since": 42, "failed": 3})
    with store.db as db:
        db.execute("CREATE TABLE pr_reviews(status TEXT,comment_status TEXT)")
        db.execute("INSERT INTO pr_reviews VALUES ('passed','failed')")
    assert health_report(config)["problems"] == [
        {"check": "review_delivery", "status": "failed", "count": 1},
        {"check": "auto_reviews", "status": "failed", "count": 3},
    ]
    store.set("auto_review_since", 43)
    assert len(health_report(config)["problems"]) == 1


@pytest.mark.parametrize("age, running", [(45, False), (10, True), (-10, False)])
def test_studio_readiness_matches_dashboard_with_queued_work(workspace, age, running):
    from opswatch.studio import Studio

    config, store = workspace
    Studio(config, store)
    store.set("studio_heartbeat", time.time() - age)
    with store.db as db:
        db.execute(
            "INSERT INTO studio_jobs(id,status,created,updated,document,private) "
            "VALUES ('one','queued',1,1,'{}','{}')"
        )
    assert (snapshot(config)["studio_worker"]["status"] == "running") is running
    assert (studio_snapshot(config)["worker"]["status"] == "running") is running
    assert (health_report(config)["status"] == "ok") is running
