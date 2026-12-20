import hashlib
import hmac
import json
import time
from uuid import uuid4

import httpx
import pytest

from opswatch.config import Config, Target
from opswatch.connectors import epoch, parse_logs
from opswatch.formatting import incident_message
from opswatch.ingest import application
from opswatch.process import parse_log_page
from opswatch.service import Service
from opswatch.storage import Store
from opswatch.studio import Studio
from opswatch.types import Observation


@pytest.fixture
async def monitor(tmp_path):
    target = Target(id="web", name="Web", kind="vercel", project="web", logs=True)
    config = Config(data_dir=str(tmp_path), targets=[target], recoveries_before_alert=1)
    store = Store(config.data_dir)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        yield Service(config, store, client)
    store.close()


def open_event(service, key="log:1", age=1000):
    kind = "security" if key.startswith("scan:") else "application error"
    evidence = (
        {"requests": 12, "distinct_probe_paths": ["/wp-login.php", "/xmlrpc.php"]}
        if kind == "security"
        else {"message": "TypeError at order.py:42", "password": "private-value"}
    )
    return service.store.observe(
        Observation("web", key, kind, False, "Recorded failure", evidence, immediate=True),
        service.config,
        now=time.time() - age,
    )


@pytest.fixture
def poll(monitor, monkeypatch):
    async def run(checks=(("collector", True), ("runtime-logs", True)), events=()):
        async def collect(target):
            coverage = [Observation(target.id, key, "monitoring", healthy, key) for key, healthy in checks]
            return [*events, *coverage], []

        monkeypatch.setattr(monitor.collector, "collect", collect)
        await monitor.check_target(monitor.config.targets[0])

    return run


@pytest.mark.parametrize(
    "checks",
    [
        [("collector", True)],
        [("runtime-logs", True)],
        [("collector", True), ("issue-coverage", True)],
        [("collector", True), ("runtime-logs", None)],
        [("collector", None), ("runtime-logs", True)],
        [("collector", True), ("runtime-logs", True), ("runtime-logs", False)],
        [("collector", True), ("runtime-logs", True), ("log-coverage", None)],
    ],
)
async def test_incomplete_poll_cannot_close_events(monitor, poll, checks):
    error, scan = open_event(monitor), open_event(monitor, "scan:unattributed")
    monitor.store.observe(Observation("web", "runtime-logs", "monitoring", True, "Old poll"), monitor.config)
    await poll(checks)
    for item in (error, scan):
        assert monitor.store.incident(item["ref"])["status"] == "open"
        check = next(c for c in monitor.store.checks() if c["key"] == item["key"])
        assert check["successes"] == 0
        assert check["evidence"] == item["evidence"]


async def test_only_consecutive_complete_polls_confirm_quiet_and_preserve_diagnosis(monitor, poll):
    monitor.config.recoveries_before_alert = 2
    error = open_event(monitor)
    store = monitor.store
    store.delivered(store.pending()[0]["id"], error)
    for healthy, expected in [(True, 1), (None, 0), (True, 1)]:
        await poll([("collector", True), ("runtime-logs", healthy)])
        assert store.incident(error["ref"])["status"] == "open"
        check = next(c for c in store.checks() if c["key"] == error["key"])
        assert check["successes"] == expected
        assert check["healthy"] == 0
        assert check["evidence"] == error["evidence"]
        assert not store.pending()
    await poll()
    resolved = store.incident(error["ref"])
    assert resolved["status"] == "resolved"
    assert resolved["evidence"] == {**error["evidence"], "recovery": {"quiet_seconds": 900}}
    assert resolved["title"] == error["title"]
    assert resolved["occurrences"] == 1
    check = next(c for c in store.checks() if c["key"] == error["key"])
    assert check["evidence"] == resolved["evidence"]
    (row,) = store.pending()
    alert = json.loads(row["payload"])
    assert alert["evidence"] == resolved["evidence"]
    message = incident_message(alert, monitor.config)
    assert "QUIET" in message
    assert "RECOVERED" not in message
    store.delivered(row["id"], alert)
    assert store.get("notification:" + error["ref"])["recovered"] is False
    result = Studio(monitor.config, store).dispatch(
        "incident_investigate", {"incident_ref": error["ref"]}, str(uuid4())
    )
    assert result["job"]["incident_ref"] == error["ref"]
    assert "private-value" not in " ".join(store.db.iterdump())


async def test_verified_recovery_keeps_its_own_current_sample(monitor):
    store, config = monitor.store, monitor.config
    failure = Observation("web", "http", "availability", False, "Down", {"http_status": 503}, immediate=True)
    opening = store.observe(failure, config)
    store.delivered(store.pending()[0]["id"], opening)
    recovery = Observation("web", "http", "availability", True, "Up", {"http_status": 200})
    alert = store.observe(recovery, config)
    assert alert["evidence"] == {"http_status": 503, "recovery": {"http_status": 200}}
    assert store.checks()[0]["evidence"] == {"http_status": 200}
    assert "RECOVERED" in incident_message(alert, config)
    store.delivered(store.pending()[0]["id"], alert)
    assert store.get("notification:" + alert["ref"])["recovered"] is True


async def test_fresh_error_interrupts_a_quiet_streak(monitor, monkeypatch):
    target = monitor.config.targets[0]
    monitor.config.recoveries_before_alert = 2
    request = {"requestPath": "/orders", "responseStatusCode": 500, "logs": [{"message": "Failed"}]}
    errors, _ = parse_logs(target, [request], monitor.store)
    error = open_event(monitor, errors[0].key)
    polls = iter([[], request, []])

    async def cli(argv, **kwargs):
        return json.dumps({"deployments": []} if argv[1] == "list" else next(polls))

    monkeypatch.setattr("opswatch.connectors.run", cli)
    for _ in range(3):
        await monitor.check_target(target)
    current = monitor.store.incident(error["ref"])
    assert current["occurrences"] == 2
    assert current["status"] == "open"
    assert current["evidence"]["status"] == 500
    assert current["evidence"]["path"] == "/orders"


async def test_quiet_scan_beyond_first_page_is_retained_and_scoped(monitor, poll):
    scan = open_event(monitor, "scan:unattributed")
    recent = open_event(monitor, age=60)
    store = monitor.store
    with store.db:
        store.db.executemany(
            "INSERT INTO incidents(target,key,kind,evidence,status,updated) "
            "VALUES(?,?,'security','{}','open',?)",
            [("other", f"scan:{n}", time.time() - 950) for n in range(201)],
        )

    await poll()
    resolved = store.incident(scan["ref"])
    assert resolved["status"] == "resolved"
    assert resolved["evidence"] == {**scan["evidence"], "recovery": {"quiet_seconds": 900}}
    assert store.incident(recent["ref"])["status"] == "open"
    assert len(store.incidents(limit=300)) == 202


async def test_retained_check_evidence_expires_with_quiet_history(monitor, poll, monkeypatch):
    error = open_event(monitor)
    scan = open_event(monitor, "scan:unattributed", age=10)
    await poll()
    later = time.time() + 2 * 86400
    monkeypatch.setattr("opswatch.storage.time.time", lambda: later)
    monitor.store.prune(1)
    assert monitor.store.incident(error["ref"]) is None
    assert all(check["key"] != error["key"] for check in monitor.store.checks())
    assert monitor.store.incident(scan["ref"])["status"] == "open"


async def test_disabled_during_processing_does_not_quiet_events(monitor, poll, monkeypatch):
    target = monitor.config.targets[0]
    error = open_event(monitor)
    observe = monitor.store.observe

    def observe_and_disable(item, *args, **kwargs):
        result = observe(item, *args, **kwargs)
        if item.key == "processing":
            target.enabled = False
        return result

    monkeypatch.setattr(monitor.store, "observe", observe_and_disable)
    await poll()
    assert monitor.store.incident(error["ref"])["status"] == "open"


@pytest.mark.parametrize(
    "settings",
    [
        {"kind": "http", "url": "https://example.com", "ingest_secret_env": "PUSH"},
        {"kind": "railway", "service": "app", "project": "proj", "logs": False},
        {"kind": "vercel", "project": "proj", "logs": False},
        {"kind": "server", "ssh_host": "host", "containers": ["app"], "logs": True},
    ],
)
async def test_collector_without_log_read_cannot_quiet_events(monitor, monkeypatch, settings):
    target = Target(id="web", name="Web", **settings)
    monitor.config.targets = [target]
    error = open_event(monitor)

    async def cli(argv, **kwargs):
        return json.dumps({"deployments": [], "Running": True})

    monkeypatch.setattr("opswatch.connectors.run", cli)
    await monitor.check_target(target)
    assert next(c for c in monitor.store.checks() if c["key"] == "collector")["healthy"] == 1
    assert monitor.store.incident(error["ref"])["status"] == "open"


async def test_a_successful_log_poll_does_not_cover_signed_push_events(monitor, poll, monkeypatch):
    target = monitor.config.targets[0]
    target.ingest_secret_env = "TEST_INGEST_SECRET"
    monkeypatch.setenv("TEST_INGEST_SECRET", "test-only")
    stamp = str(int(time.time()))
    body = b'[{"message":"Pushed failure","level":"error"}]'
    signature = hmac.new(b"test-only", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application(monitor))) as client:
        response = await client.post(
            "http://test/events/web",
            content=body,
            headers={"x-opswatch-timestamp": stamp, "x-opswatch-signature": signature},
        )
    assert response.status_code == 200
    (pushed,) = monitor.store.incidents()
    legacy = open_event(monitor)
    polled = Observation("web", "log:2", "application error", False, "Polled failure", immediate=True)
    await poll(events=[polled])
    later = time.time() + 901
    monkeypatch.setattr("opswatch.service.time.time", lambda: later)
    await poll()
    assert monitor.store.incident(pushed["ref"])["status"] == "open"
    assert monitor.store.incident(legacy["ref"])["status"] == "open"
    assert [item["key"] for item in monitor.store.incidents(status="resolved")] == [polled.key]


@pytest.mark.parametrize("stream", ["http-logs", "runtime-logs"])
async def test_railway_cannot_confirm_quiet_from_one_stream(monitor, poll, stream):
    monitor.config.targets = [
        Target(id="web", name="Web", kind="railway", service="app", project="p", logs=True)
    ]
    error = open_event(monitor)
    await poll([("collector", True), (stream, True)])
    assert monitor.store.incident(error["ref"])["status"] == "open"


async def test_railway_needs_both_streams_and_a_complete_page(monitor, monkeypatch):
    target = Target(id="web", name="Web", kind="railway", service="app", project="proj", logs=True)
    monitor.config.targets = [target]
    error = open_event(monitor)
    pages = iter([{"logs": [], "pagination": {"next": "cursor"}}, {"logs": []}])

    async def cli(argv, **kwargs):
        if argv[1] == "deployment":
            return "[]"
        return json.dumps(next(pages)) if "--http" in argv else "[]"

    monkeypatch.setattr("opswatch.connectors.run", cli)
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "open"
    assert monitor.store.get("log-poll:web:http-logs") is None
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "resolved"


async def test_sentry_only_quiets_issues_from_a_complete_result(monitor, monkeypatch):
    target = Target(id="web", name="Web", kind="sentry", organization="org", project="proj")
    monitor.config.targets = [target]
    issue = open_event(monitor, "sentry:123")
    error, scan = open_event(monitor), open_event(monitor, "scan:unattributed")
    partial = [{}, {"data": [], "hasMore": True}, [{"id": "1", "lastSeen": 1}] * 1000, [{"id": "2"}]]
    pages = iter([*partial, []])

    async def cli(argv, **kwargs):
        return json.dumps(next(pages))

    monkeypatch.setattr("opswatch.connectors.run", cli)
    for _ in partial:
        await monitor.check_target(target)
        assert monitor.store.incident(issue["ref"])["status"] == "open"
        assert monitor.store.get("sentry-poll:web") is None
    await monitor.check_target(target)
    assert monitor.store.incident(issue["ref"])["status"] == "resolved"
    assert monitor.store.incident(error["ref"])["status"] == "open"
    assert monitor.store.incident(scan["ref"])["status"] == "open"


async def test_server_checks_every_journal_for_truncation(monitor, monkeypatch):
    target = Target(id="web", name="Web", kind="server", ssh_host="host", units=["web", "api"], logs=True)
    monitor.config.targets = [target]
    error = open_event(monitor)
    pages = iter([[{"MESSAGE": "info"}] * 200, [], [], []])

    async def cli(argv, **kwargs):
        return "active" if "systemctl" in argv[-1] else json.dumps(next(pages))

    monkeypatch.setattr("opswatch.connectors.run", cli)
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "open"
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "resolved"


async def test_file_reader_requires_complete_lines_and_can_confirm_idle_eof(monitor, tmp_path):
    path = tmp_path / "test.jsonl"
    target = Target(id="web", name="Web", kind="logfile", log_path=str(path))
    monitor.config.targets = [target]
    error = open_event(monitor)
    path.write_text('{"message":"ok"}\n{"message":"incomplete')
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "open"
    with path.open("a") as stream:
        stream.write('"}\n')
    monitor.config.recoveries_before_alert = 2
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "open"
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "resolved"


async def test_file_rotation_starts_a_new_coverage_window(monitor, tmp_path, monkeypatch):
    path = tmp_path / "test.jsonl"
    target = Target(id="web", name="Web", kind="logfile", log_path=str(path))
    monitor.config.targets = [target]
    path.write_text('{"message":"before rotation"}\n')
    await monitor.check_target(target)
    error = open_event(monitor)
    path.rename(tmp_path / "old.jsonl")
    path.touch()
    await monitor.check_target(target)
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "open"
    later = time.time() + 901
    monkeypatch.setattr("opswatch.connectors.time.time", lambda: later)
    await monitor.check_target(target)
    assert monitor.store.incident(error["ref"])["status"] == "resolved"


@pytest.mark.parametrize(
    "page",
    [
        '{"logs":null}',
        '{"entries":"unexpected"}',
        '{"data":[{}]}',
        '{"error":"offline","logs":[]}',
        '{}\n{"error":"incomplete"}\n{"message":"ok"}',
        '[{"message":"ok"}, null]',
        '[]\n{"entries":[],"pagination":{"next":1}}',
    ],
)
def test_unrecognized_page_rows_prevent_quiet(page):
    assert parse_log_page(page)[1]


async def test_nested_bad_messages_keep_parent_http_failure(monitor):
    rows, partial = parse_log_page('{"requestPath":"/orders","responseStatusCode":503,"logs":[null]}')
    assert partial
    errors, _ = parse_logs(monitor.config.targets[0], rows, monitor.store)
    assert errors[0].evidence["status"] == 503


def test_nonfinite_timestamps_are_not_valid_samples():
    assert epoch(float("inf")) == epoch(float("nan")) == 0


async def test_identical_appends_are_distinct_but_retries_are_idempotent(monitor, tmp_path, monkeypatch):
    path = tmp_path / "orders.jsonl"
    target = Target(id="web", name="Web", kind="logfile", log_path=str(path))
    monitor.config.targets = [target]
    start = time.time()
    for i in range(3):
        now = start + i * 901
        monkeypatch.setattr("opswatch.connectors.time.time", lambda now=now: now)
        with path.open("a") as stream:
            stream.write('{"level":"error","message":"Order failed"}\n')
        # Simulate a restart after the failure committed but before the cursor did.
        batch, _ = await monitor.collector.logfile(target)
        monitor.store.observe(batch[0], monitor.config)
        await monitor.check_target(target)
        (incident,) = monitor.store.incidents()
        assert incident["occurrences"] == i + 1
        assert incident["status"] == "open"


async def test_oversized_line_does_not_block_later_events_or_certify_quiet(monitor, tmp_path):
    path = tmp_path / "orders.jsonl"
    target = Target(id="web", name="Web", kind="logfile", log_path=str(path))
    monitor.config.targets = [target]
    path.touch()
    await monitor.check_target(target)
    original = open_event(monitor)
    path.write_bytes(b"x" * (512 * 1024 + 50) + b'\n{"level":"error","message":"Fresh"}\n')
    await monitor.check_target(target)
    assert monitor.store.get("file:web")["skipping"] is True
    await monitor.check_target(target)
    assert monitor.store.get("file:web")["offset"] == path.stat().st_size
    assert len(monitor.store.incidents()) == 2
    assert monitor.store.incident(original["ref"])["status"] == "open"


@pytest.mark.parametrize("push_first", [True, False])
async def test_same_failure_from_mixed_sources_cannot_be_closed_by_poll(
    monitor, poll, monkeypatch, push_first
):
    target = monitor.config.targets[0]
    target.ingest_secret_env = "PUSH"
    records = [{"level": "error", "message": "Remote call failed"}]
    for pushed in (push_first, not push_first, False):
        rows, _ = parse_logs(target, records, monitor.store, pushed=pushed)
        if pushed:
            rows[0].evidence["source"] = "ingest"
            monitor.store.observe(rows[0], monitor.config)
        else:
            await poll(events=rows)
    later = time.time() + 901
    monkeypatch.setattr("opswatch.service.time.time", lambda: later)
    await poll()
    (incident,) = monitor.store.incidents()
    assert incident["evidence"]["source"] == "mixed"
    assert incident["occurrences"] == 2


async def test_newer_failure_from_another_connection_invalidates_quiet_snapshot(monitor, poll, monkeypatch):
    item = open_event(monitor)
    candidates = monitor.store.quiet_candidates

    def interleaved_read(*args):
        rows = candidates(*args)
        other = Store(monitor.config.data_dir)
        try:
            other.observe(
                Observation(
                    "web",
                    item["key"],
                    item["kind"],
                    False,
                    "New failure",
                    {"source": "ingest"},
                    immediate=True,
                ),
                monitor.config,
            )
        finally:
            other.close()
        return rows

    monkeypatch.setattr(monitor.store, "quiet_candidates", interleaved_read)
    await poll()
    current = monitor.store.incident(item["ref"])
    assert current["status"] == "open"
    assert current["occurrences"] == 2
    assert current["title"] == "New failure"
    assert "recovery" not in current["evidence"]
    assert next(c for c in monitor.store.checks() if c["key"] == item["key"])["successes"] == 0


async def test_capped_journal_retries_full_quiet_window_without_aging_for_a_day(monitor, monkeypatch):
    target = Target(id="web", name="Web", kind="server", ssh_host="host", units=["web"], logs=True)
    start = time.time()
    monitor.store.set("log-poll:web:log-coverage", start - 3600)
    gap = monitor.collector.log_result(target, "log-coverage", 200, start, limit=200)
    monitor.store.observe(gap, monitor.config)
    later = start + 910
    monkeypatch.setattr("opswatch.connectors.time.time", lambda: later)
    _, oldest, _ = monitor.collector.log_window(target, "log-coverage")
    assert oldest == later - 900
    assert monitor.store.get("log-poll:web:log-coverage") == start - 3600
    assert monitor.store.incidents()[0]["key"] == "log-coverage"
