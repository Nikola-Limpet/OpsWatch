"""Follow slow queries across measured recovery, partial coverage and quiet windows."""

import json
import time
from contextlib import closing

import httpx
import pytest

from opswatch.config import Config
from opswatch.dashboard import snapshot
from opswatch.formatting import incident_message, status_message
from opswatch.service import Service
from opswatch.storage import Store


class Statistics:
    def __init__(self):
        self.reset = "first"
        self.stats_since = None
        self.calls = 100
        self.elapsed = 10000
        self.visible = self.available = self.identified = True
        self.change_during_read = False
        self.now = 1000000.0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def connect(self, *args, **kwargs):
        assert "default_transaction_read_only=on" in kwargs["options"]
        return self

    def cursor(self):
        return self

    async def execute(self, sql):
        self.sql = sql

    async def fetchone(self):
        return {"exists": self.available} if "EXISTS" in self.sql else {"stats_reset": self.reset}

    async def fetchall(self):
        assert "LIMIT 200" in self.sql
        if self.change_during_read:
            self.reset = "changed"
        if not self.visible:
            return []
        return [
            {
                "userid": "1",
                "dbid": "2",
                "queryid": "3" if self.identified else None,
                "query": "SELECT * FROM orders WHERE id=$1",
                "calls": self.calls,
                "total_exec_time": self.elapsed,
                "stats_since": self.stats_since,
            }
        ]

    async def poll(self, *, seconds=300, calls=0, mean=500):
        self.now += seconds
        self.calls += calls
        self.elapsed += mean * calls
        await self.service.check_target(self.config.targets[0])
        self.store.set("heartbeat", self.now)

    def query(self):
        return next(row for row in self.store.checks() if row["kind"] == "query performance")

    def incident(self):
        return self.store.incident("OW-0001")


@pytest.fixture
async def db(tmp_path, monkeypatch):
    fake = Statistics()
    fake.config = Config(
        data_dir=str(tmp_path),
        targets=[
            dict(
                id="db",
                name="Orders",
                kind="postgres",
                dsn_env="TEST_DSN",
                slow_ms=100,
                min_query_calls=5,
                interval_seconds=300,
            )
        ],
    )
    monkeypatch.setenv("TEST_DSN", "fake")
    monkeypatch.setattr(time, "time", lambda: fake.now)
    monkeypatch.setattr("opswatch.connectors.psycopg.AsyncConnection.connect", fake.connect)
    with closing(Store(fake.config.data_dir)) as store:
        async with httpx.AsyncClient() as client:
            fake.store = store
            fake.service = Service(fake.config, store, client)
            await fake.poll()
            await fake.poll(calls=5)
            assert fake.incident()["status"] == "open"
            store.delivered(store.pending()[0]["id"], fake.incident())
            yield fake


@pytest.mark.parametrize("visible", [False, True])
async def test_quiet_keeps_original_evidence_and_last_sample_time_without_claiming_speed(db, visible):
    db.visible = visible
    last = db.now
    await db.poll(calls=2)
    assert db.query()["title"] == "No recent sample"
    assert db.query()["checked"] == last and db.query()["healthy"] is None
    assert "ATTENTION" in status_message(db.store.checks(), db.config, db.now)
    await db.poll(calls=1)
    assert db.incident()["status"] == "open"
    assert snapshot(db.config)["services"][0]["status"] == "warning"
    await db.poll(calls=1)
    incident = db.incident()
    assert incident["status"] == "resolved"
    recovery = incident["evidence"]["recovery"]
    assert recovery["sample_reason"] == ("insufficient_interval" if visible else "outside_sample")
    assert recovery["quiet_seconds"] == 900 and recovery["polls"] == 3
    assert recovery["last_sample_at"] == last
    assert incident["evidence"]["interval_mean_ms"] == 500
    data = snapshot(db.config)
    assert data["summary"]["open_incidents"] == 0 and data["services"][0]["status"] == "healthy"
    assert data["queries"][0]["healthy"] is None and data["queries"][0]["checked"] == last
    assert data["queries"][0]["evidence"]["quiet"] is True
    assert "OK" in status_message(db.store.checks(), db.config, db.now)
    message = incident_message(incident, db.config)
    assert "QUIET" in message and "No recent sample" in message and "RECOVERED" not in message
    alert = db.store.pending()[0]
    db.store.delivered(alert["id"], json.loads(alert["payload"]))
    assert not db.store.get("notification:OW-0001")["recovered"]
    await db.poll()
    assert not db.store.pending()


async def test_verified_fast_intervals_recover_and_never_count_a_gap_as_success(db):
    await db.poll(calls=10, mean=20)
    assert db.query()["successes"] == 1
    await db.poll()
    assert db.query()["successes"] == 0
    await db.poll(calls=10, mean=20)
    assert db.incident()["status"] == "open"
    await db.poll(calls=10, mean=25)
    assert db.incident()["status"] == "resolved" and db.query()["healthy"] == 1
    assert db.incident()["evidence"]["recovery"]["interval_mean_ms"] == 25
    assert "sample_status" not in db.query()["evidence"]
    assert "RECOVERED" in incident_message(db.incident(), db.config)


async def test_previously_fast_query_expires_without_reopening_or_reclassifying_recovery(db):
    await db.poll(calls=10, mean=20)
    await db.poll(calls=10, mean=25)
    last = db.query()["checked"]
    resolved = db.incident()
    assert resolved["status"] == "resolved"
    await db.poll()
    query = db.query()
    assert query["title"] == "No recent sample"
    assert query["healthy"] is None
    assert query["checked"] == last
    assert query["evidence"]["interval_mean_ms"] == 25
    assert "quiet" not in query["evidence"]
    assert "OK" in status_message(db.store.checks(), db.config, db.now)
    assert db.incident() == resolved
    assert snapshot(db.config)["services"][0]["status"] == "healthy"


@pytest.mark.parametrize("break_at", ["reset", "mid_poll", "individual", "outage", "permissions", "gap"])
async def test_lost_coverage_or_reset_restarts_the_quiet_period(db, break_at):
    await db.poll()
    await db.poll()
    if break_at == "reset":
        db.reset = "second"
    elif break_at == "mid_poll":
        db.change_during_read = True
    elif break_at == "individual":
        db.calls = db.elapsed = 0
    elif break_at == "outage":
        db.available = False
    elif break_at == "permissions":
        db.identified = False
    await db.poll(seconds=1200 if break_at == "gap" else 300)
    assert db.incident()["status"] == "open" and not db.store.pending()
    db.available = db.identified = True
    db.change_during_read = False
    await db.poll()
    await db.poll()
    assert db.incident()["status"] == "open"
    await db.poll()
    await db.poll()
    assert db.incident()["evidence"]["recovery"]["sample_status"] == "no_recent_sample"


async def test_a_new_slow_measurement_restarts_the_quiet_window_and_reopens_after_quiet(db):
    await db.poll()
    await db.poll()
    await db.poll(calls=10, mean=800)
    assert db.query()["healthy"] == 0 and db.incident()["occurrences"] == 2
    await db.poll()
    await db.poll()
    assert db.incident()["status"] == "open"
    await db.poll()
    assert db.incident()["status"] == "resolved"
    await db.poll(calls=10, mean=400)
    assert db.store.incident("OW-0002")["status"] == "open"
    assert db.query()["evidence"]["interval_mean_ms"] == 400


async def test_important_mode_never_sends_quiet_as_recovery_and_retention_keeps_open_queries(db):
    db.config.telegram.notifications = "important"
    await db.poll()
    await db.poll()
    await db.poll()
    assert db.incident()["status"] == "resolved" and not db.store.pending()
    db.now += 2 * 86400
    db.store.prune(1)
    assert not any(row["kind"] == "query performance" for row in db.store.checks())


async def test_postgres_window_survives_restart_but_a_stale_poll_cannot_close_a_new_alert(db):
    await db.poll()
    await db.poll()
    with closing(Store(db.config.data_dir)) as other:
        db.service = Service(db.config, other, db.service.client)
        await db.poll(calls=5, mean=500)
        current = db.incident()
        assert current["status"] == "open" and current["occurrences"] == 2
        items, _ = await db.service.collector.collect(db.config.targets[0])
        other.observe_query_poll(db.config.targets[0], items, db.config, db.now - 1)
        assert db.query()["healthy"] == 0 and db.incident()["status"] == "open"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("changed", [False, True])
async def test_equal_start_after_first_save_advances_recovery_once(db, reverse, changed):
    target = db.config.targets[0]
    db.now += 30
    completed = []
    for _ in range(2):
        started, clock = db.store.begin_query_poll("db")
        items, _ = await db.service.collector.collect(target, poll_started=started, clock=clock)
        completed.append((items, clock))
        if changed and len(completed) == 1:
            db.calls += 5
            db.elapsed += 5000
    accepted_clock = completed[0 if changed else 1][1]
    assert db.store.get("pg_saved_clock:db") == accepted_clock
    if reverse:
        completed.reverse()
    for items, clock in completed:
        db.store.observe_query_poll(target, items, db.config, started, clock=clock)
    assert db.store.get("pg_window:db")["through"] == db.now
    assert db.query()["evidence"]["no_sample_polls"] == 1


async def test_newer_tied_failure_interrupts_an_already_observed_success(db):
    await db.poll(calls=5, mean=10)
    assert db.query()["successes"] == 1
    started, clock = db.store.begin_query_poll("db")
    assert started == db.store.get("pg_window:db")["through"]
    db.store.observe_query_poll(db.config.targets[0], [], db.config, started, clock=clock)
    assert db.query()["successes"] == 0
    assert db.store.get("pg:db") is None
    assert "epoch" not in db.store.get("pg_window:db")


async def test_same_time_late_failure_cannot_erase_newer_success(db):
    await db.poll(calls=5, mean=10)
    target = db.config.targets[0]
    db.now += 30
    started, first = db.store.begin_query_poll("db")
    same_start, second = db.store.begin_query_poll("db")
    assert started == same_start
    baseline, _, generation, reset = db.store.query_baseline("db")
    assert db.store.save_query_baseline(
        "db", baseline, db.now, same_start, generation=generation, reset=reset, clock=second
    )
    window = db.store.get("pg_window:db")
    db.store.observe_query_poll(target, [], db.config, started, clock=first)
    assert db.store.get("pg:db") == baseline
    assert db.store.get("pg_window:db") == window
    assert db.query()["successes"] == 1
    assert first != second


async def test_interrupt_after_clock_rollback_fences_outstanding_poll(db):
    db.now += 100
    started, clock = db.store.begin_query_poll("db")
    db.now -= 10
    db.store.interrupt_quiet("db")
    db.now = started + 1
    assert not db.store.save_query_baseline("db", {}, db.now, started, clock=clock)
    assert db.store.get("pg:db") is None
    assert db.store.get("pg_sample:db") is None
    await db.poll()
    assert db.store.get("pg_started:db") == db.now


async def test_global_reset_during_read_rejects_larger_counters_without_statement_epochs(db):
    db.now += 30
    db.calls += 50
    db.elapsed += 50000
    db.change_during_read = True
    assert db.stats_since is None
    items, _ = await db.service.collector.collect(db.config.targets[0])
    (statistics,) = [item for item in items if item.key == "query-statistics"]
    assert statistics.healthy is None
    assert "reset during collection" in statistics.title
    assert not any(item.kind == "query performance" for item in items)
    assert db.store.get("pg_started:db") < db.now


@pytest.mark.parametrize("rewind", [10, 600])
async def test_rollback_during_collection_breaks_recovery_even_if_clock_catches_up(db, monkeypatch, rewind):
    await db.poll(calls=5, mean=10)
    assert db.query()["successes"] == 1
    fetch = db.fetchall
    clock = db.store.get("pg_clock:db", 0)

    async def rewind_during_read():
        db.now -= rewind
        return await fetch()

    with monkeypatch.context() as patch:
        patch.setattr(db, "fetchall", rewind_during_read)
        await db.poll(calls=5, mean=10)
    assert db.store.get("pg:db") is None
    assert db.store.get("pg_clock:db") > clock
    assert db.query()["successes"] == 0
    db.now += rewind
    await db.poll(calls=5, mean=10)
    assert db.store.get("pg:db")
    assert db.query()["successes"] == 0
    assert db.incident()["status"] == "open"
    await db.poll(calls=5, mean=10)
    assert db.query()["successes"] == 1


async def test_clock_rollback_restarts_measurement_and_rejects_old_poll_results(db):
    target = db.config.targets[0]
    old_start, old_clock = db.store.begin_query_poll("db")
    db.now -= 3600
    await db.poll(calls=10, mean=900)
    assert db.incident()["occurrences"] == 1
    assert db.store.get("pg_started:db") == db.now
    assert db.store.get("pg_window:db")["through"] == db.now
    assert not db.store.save_query_baseline("db", {}, old_start + 1, old_start, clock=old_clock)
    db.store.observe_query_poll(target, [], db.config, old_start, clock=old_clock)
    await db.poll(calls=5, mean=600)
    assert db.query()["evidence"]["interval_calls"] == 5
    assert db.query()["evidence"]["interval_mean_ms"] == 600
    assert db.incident()["occurrences"] == 2


async def test_rollback_during_inflight_poll_fences_late_failure(db):
    target = db.config.targets[0]
    last_sample = db.now
    db.now += 100
    old_start, old_clock = db.store.begin_query_poll("db")
    # The clock is still ahead of the last successful sample.
    await db.poll(seconds=-50, calls=5, mean=10)
    assert last_sample < db.now < old_start
    baseline = db.store.query_baseline("db")
    window = db.store.get("pg_window:db")
    assert baseline[2] == db.now
    db.store.observe_query_poll(target, [], db.config, old_start, clock=old_clock)
    assert db.store.query_baseline("db") == baseline
    assert db.store.get("pg_window:db") == window
    await db.poll(calls=5, mean=600)
    assert db.query()["evidence"]["interval_calls"] == 5


@pytest.mark.parametrize("newer_reset", ["2026-12-21T06:00:00Z", "2026-12-21T06:01:00Z"])
async def test_delayed_populated_read_cannot_replace_empty_baseline(db, monkeypatch, newer_reset):
    target = db.config.targets[0]
    db.reset = "2026-12-21T06:00:00Z"
    db.now += 30
    started = db.now
    save = db.store.save_query_baseline

    def commit_empty_first(*args, **kwargs):
        monkeypatch.setattr(db.store, "save_query_baseline", save)
        assert save("db", {}, started, started - 1, generation=kwargs["generation"], reset=newer_reset)
        return save(*args, **kwargs)

    monkeypatch.setattr(db.store, "save_query_baseline", commit_empty_first)
    items, _ = await db.service.collector.collect(target, poll_started=started)
    assert any(item.key == "query-statistics" and item.healthy for item in items)
    assert db.store.query_baseline("db") == ({}, started, started - 1, newer_reset)


@pytest.mark.parametrize("reset_field", [None, "stats_since", "reset", "empty", "unknown"])
async def test_late_snapshot_cannot_roll_back_overlapping_query_counters(db, monkeypatch, reset_field):
    target = db.config.targets[0]
    newer, _, generation, _ = db.store.query_baseline("db")
    counter = next(iter(newer.values()))
    empty = reset_field == "empty"
    if reset_field == "unknown":
        counter.update(calls=2, time=20)
    elif reset_field and not empty:
        # The pre-reset snapshot has larger counters and an earlier time in UTC.
        setattr(db, reset_field, "2026-12-21T13:00:00+07:00")
        counter[reset_field] = "2026-12-21T06:01:00Z"
        counter.update(calls=2, time=20)
    else:
        counter["calls"] += 5
        counter["time"] += 50
    db.now += 30
    started = db.now
    fetch = db.fetchall

    async def stalled_read():
        rows = await fetch()
        db.now += 1
        assert db.store.save_query_baseline("db", newer, db.now, started - 1, generation=generation)
        db.now += 1
        return [] if empty else rows

    with monkeypatch.context() as patch:
        patch.setattr(db, "fetchall", stalled_read)
        items, _ = await db.service.collector.collect(target, poll_started=started)
    assert any(item.key == "query-statistics" and item.healthy for item in items)
    assert db.store.get("pg:db") == newer
    assert not any(item.kind == "query performance" for item in items)
    if reset_field in {"stats_since", "reset"}:
        setattr(db, reset_field, counter[reset_field])
    db.calls = counter["calls"] + 5
    db.elapsed = counter["time"] + 5000
    db.now += 10
    items, _ = await db.service.collector.collect(target, poll_started=db.now)
    (sample,) = [item for item in items if item.kind == "query performance"]
    assert sample.evidence["interval_calls"] == 5
    assert sample.evidence["interval_total_ms"] == 5000


async def test_retry_does_not_replace_a_more_recent_sample(db, monkeypatch):
    await db.poll(calls=5, mean=10)
    assert db.query()["successes"] == 1
    target = db.config.targets[0]
    newer, _, generation, _ = db.store.query_baseline("db")
    next(iter(newer.values()))["calls"] += 10
    db.now += 30
    save = db.store.save_query_baseline

    def finish_later_sample(*args, **kwargs):
        monkeypatch.setattr(db.store, "save_query_baseline", save)
        assert save("db", newer, db.now + 1, db.now - 1, generation=generation)
        return save(*args, **kwargs)

    monkeypatch.setattr(db.store, "save_query_baseline", finish_later_sample)
    items, _ = await db.service.collector.collect(target, poll_started=db.now)
    assert any(item.key == "query-statistics" and item.healthy for item in items)
    assert not any(item.kind == "query performance" for item in items)
    assert db.store.get("pg:db") == newer
    assert db.store.get("pg_sample:db") == db.now + 1
    window = db.store.get("pg_window:db")
    before = db.query()
    db.store.observe_query_poll(target, items, db.config, db.now)
    assert db.store.get("pg_window:db") == window
    assert db.query()["successes"] == before["successes"]
    assert db.query()["evidence"] == before["evidence"]


async def test_overlapping_successful_polls_measure_remaining_slow_calls_once(db, monkeypatch):
    target = db.config.targets[0]
    previous, _, generation, _ = db.store.query_baseline("db")
    first = next(iter(previous.values()))
    db.stats_since = first["stats_since"] = "2026-12-21T05:00:00Z"
    first["calls"] += 5
    first["time"] += 50
    db.calls += 10
    db.elapsed += 5050
    db.now += 30
    started = db.now
    db.now += 2
    save = db.store.save_query_baseline

    def finish_earlier_poll(*args, **kwargs):
        monkeypatch.setattr(db.store, "save_query_baseline", save)
        assert save("db", previous, started + 1, started - 1, generation=generation)
        return save(*args, **kwargs)

    monkeypatch.setattr(db.store, "save_query_baseline", finish_earlier_poll)
    items, _ = await db.service.collector.collect(target, poll_started=started)
    (sample,) = [item for item in items if item.kind == "query performance"]
    assert sample.healthy is False
    assert sample.evidence["interval_calls"] == 5
    assert sample.evidence["interval_total_ms"] == 5000
    db.now += 10
    items, _ = await db.service.collector.collect(target, poll_started=db.now)
    assert not any(item.kind == "query performance" for item in items)


@pytest.mark.parametrize("calls", [2, 5])
async def test_failure_after_baseline_read_discards_deltas_but_keeps_fresh_counters(db, monkeypatch, calls):
    target = db.config.targets[0]
    previous = db.store.get("pg:db")
    history = db.store.db.execute("SELECT * FROM query_history").fetchall()
    save = db.store.save_query_baseline
    db.now += 30
    db.calls += calls
    db.elapsed += calls * 1000

    def interrupt_then_save(*args, **kwargs):
        db.store.observe_query_poll(target, [], db.config, db.now - 1)
        return save(*args, **kwargs)

    monkeypatch.setattr(db.store, "save_query_baseline", interrupt_then_save)
    items, _ = await db.service.collector.collect(target, poll_started=db.now)
    assert not any(item.kind == "query performance" for item in items)
    assert db.store.get("pg_started:db") == db.now
    assert db.store.get("pg:db") != previous
    assert db.store.db.execute("SELECT * FROM query_history").fetchall() == history
    assert db.query()["evidence"]["interval_mean_ms"] == 500


async def test_late_slow_poll_cannot_return_stale_query_alerts(db):
    target = db.config.targets[0]
    older_start = db.now + 1
    await db.poll(calls=5, mean=10)
    baseline = db.store.get("pg:db")
    assert db.query()["successes"] == 1

    # The earlier request finishes last, after another five slow calls.
    db.calls += 5
    db.elapsed += 5000
    db.now += 1
    items, _ = await db.service.collector.collect(target, poll_started=older_start)
    assert any(item.key == "query-statistics" and item.healthy for item in items)
    assert not any(item.kind == "query performance" for item in items)
    assert db.store.get("pg:db") == baseline

    items, _ = await db.service.collector.collect(target, poll_started=db.now)
    assert any(item.kind == "query performance" and item.healthy is False for item in items)


async def test_postgres_collector_stores_the_supplied_poll_start_separately_from_sample_time(db):
    target = db.config.targets[0]
    started = db.now + 10
    db.now += 30
    await db.service.collector.collect(target, poll_started=started)
    assert db.store.get("pg_started:db") == started
    assert db.store.get("pg_sample:db") == db.now


async def test_late_failed_poll_cannot_erase_a_newer_baseline_or_recovery(db):
    await db.poll(calls=5, mean=10)
    target = db.config.targets[0]
    baseline = db.store.get(f"pg:{target.id}")
    before = db.query()
    assert baseline and before["successes"] == 1
    db.store.observe_query_poll(target, [], db.config, db.now - 1)
    db.store.save_query_baseline(target.id, {}, db.now + 1, db.now - 1)
    assert db.store.get(f"pg:{target.id}") == baseline
    assert db.query()["successes"] == 1


async def test_interruption_rejects_old_and_in_flight_polls_until_a_fresh_sample(db):
    await db.poll(calls=5, mean=10)
    baseline = db.store.get("pg:db")
    assert baseline
    db.now += 10
    db.store.interrupt_quiet("db")
    for started in (db.now - 11, db.now - 1, db.now):
        db.store.save_query_baseline("db", baseline, db.now + 1, started)
        db.store.observe_query_poll(db.config.targets[0], [], db.config, started)
        assert db.store.get("pg:db") is None
        assert db.store.get("pg_sample:db") is None
        assert db.store.get("pg_window:db") == {"through": db.now}
    await db.poll(calls=5, mean=10)
    assert db.store.get("pg:db")
    assert db.store.get("pg_window:db")["through"] == db.now


async def test_failure_between_baseline_save_and_window_update_is_ignored(db):
    await db.poll(calls=5, mean=10)
    target = db.config.targets[0]
    baseline = db.store.get("pg:db")
    assert db.query()["successes"] == 1
    db.store.save_query_baseline("db", baseline, db.now + 31, db.now + 30, generation=db.now)
    db.store.save_query_baseline("db", {}, db.now + 30, db.now + 30)
    assert db.store.get("pg_sample:db") == db.now + 31
    assert db.store.get("pg:db") == baseline
    db.store.observe_query_poll(target, [], db.config, db.now + 20)
    assert db.store.get("pg:db") == baseline
    assert db.store.get("pg_started:db") == db.now + 30
    assert db.query()["successes"] == 1
    db.store.observe_query_poll(target, [], db.config, db.now + 30)
    assert db.store.get("pg:db") is None
    db.store.save_query_baseline("db", baseline, db.now + 32, db.now + 30)
    assert db.store.get("pg:db") is None


async def test_low_volume_is_visible_without_triggering_or_overwriting_an_alert(db):
    await db.poll(calls=1, mean=1500)
    assert db.query()["evidence"]["interval_calls"] == 5
    assert db.incident()["occurrences"] == 1
    await db.poll(calls=5, mean=20)
    await db.poll(calls=5, mean=20)
    assert db.incident()["status"] == "resolved"
    await db.poll(calls=1, mean=1500)
    (sample,) = snapshot(db.config)["queries"]
    assert sample["healthy"] is None
    assert sample["evidence"]["interval_calls"] == 1
    assert sample["evidence"]["min_query_calls"] == 5
    assert len(sample["history"]) >= 2
    assert not db.store.incidents()
