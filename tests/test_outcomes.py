"""Operator feedback never changes review conclusions or leaves the local dashboard."""

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from opswatch import cli
from opswatch.cloud_bridge import relay_snapshot
from opswatch.config import Config
from opswatch.dashboard import application, snapshot
from opswatch.outcomes import outcomes, outcomes_text
from opswatch.reviews import PullRequests
from opswatch.storage import Store

DAY = 86400
NOW = 100 * DAY
RATE = "/api/reviews/feedback"


@pytest.fixture
def config(tmp_path):
    return Config(
        data_dir=str(tmp_path),
        repair={
            "enabled": True,
            "repositories": [{"id": "cart", "github": "owner/cart", "checks": [["true"]]}],
        },
        targets=[
            {
                "id": "cart",
                "kind": "http",
                "name": "Cart",
                "url": "https://example.org",
                "repair_repo": "cart",
            }
        ],
    )


def test_outcomes_cli_does_not_create_storage(tmp_path, monkeypatch, capsys):
    path = tmp_path / "local.yaml"
    path.write_text("data_dir: missing\n")
    monkeypatch.setattr(
        sys, "argv", ["opswatch", "--config", str(path), "outcomes", "--days", "30", "--json"]
    )
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert result["days"] == 30
    assert result["previous"]["through"] == result["current"]["from"]
    assert result["current"]["reviews"]["median_ms"] is None
    assert result["current"]["ratings"]["precision"] is None
    assert "Precision on rated findings   unmeasured · 0 rated" in outcomes_text(result)
    assert "unmeasured" in outcomes_text(result)
    assert not (tmp_path / "missing").exists()


def metrics(elapsed_ms, **changes):
    data = {
        "calls": 2,
        "batches": 1,
        "elapsed_ms": elapsed_ms,
        "citation_retries": 0,
        "citation_successes": 0,
        "over_budget": 0,
    }
    return json.dumps({**data, **changes})


def test_model_waits_include_stopped_attempts_but_exclude_untimed_history(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))
    model = "gpt-6.3-astra"
    first = metrics(
        2000, model=model, nightly_calls=2, timed_calls=2, total_call_ms=2250, slowest_call_ms=1750
    )
    stopped = metrics(
        3100, model=model, nightly_calls=2, timed_calls=2, total_call_ms=5750, slowest_call_ms=3000
    )
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute("CREATE TABLE pr_reviews(id INTEGER PRIMARY KEY, status TEXT, created REAL, metrics TEXT)")
        db.executemany(
            "INSERT INTO pr_reviews(status,created,metrics) VALUES(?,?,?)",
            [
                ("passed", NOW, first),
                ("interrupted", NOW, stopped),
                ("passed", NOW, metrics(7000, model=model)),
                ("passed", NOW - 8 * DAY, first),
            ],
        )
    report = outcomes(config)
    current = report["current"]["reviews"]["by_model"][model]
    assert current["calls"] == 6
    assert current["timed_calls"] == current["nightly_calls"] == 4
    assert current["total_call_ms"] == 8000
    assert current["slowest_call_ms"] == 3000
    assert current["calls_on_stopped_reviews"] == 2
    assert current["usage_calls"] == 0
    previous = report["previous"]["reviews"]["by_model"][model]
    assert previous["slowest_call_ms"] == 1750
    assert previous["calls_on_stopped_reviews"] == 0
    text = outcomes_text(report)
    assert "4 timed calls · mean 2.00s · slowest 3.00s" in text
    assert text.count("2 calls on stopped reviews") == 1


def test_outcomes_count_each_stop_once_without_returning_diagnostics(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))
    reason = "PR changed during review. Request a new review."
    public_model = "gpt-6.3-astra"
    private = "private-provider-response"
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE pr_reviews(id INTEGER PRIMARY KEY, status TEXT, created REAL, "
            "started REAL, error TEXT, metrics TEXT)"
        )
        db.executemany(
            "INSERT INTO pr_reviews(status,created,started,error,metrics) VALUES (?,?,?,?,?)",
            [
                ("blocked", NOW, NOW, None, metrics(1, model=public_model, stop_reason="rejected")),
                ("blocked", NOW, NOW, None, metrics(9, model=public_model, stop_reason="timeout")),
                ("blocked", NOW, NOW, None, None),
                ("blocked", NOW, None, reason, "bad"),
                ("blocked", NOW, NOW, reason + private, metrics(5, model=private, stop_reason=private)),
                ("interrupted", NOW, None, private, None),
                ("passed", NOW, NOW, None, metrics(2, model=public_model, stop_reason="rejected")),
                ("reviewing", NOW, NOW, None, metrics(2, model=public_model)),
                ("blocked", NOW - 8 * DAY, None, private, None),
            ],
        )
    report = outcomes(config)
    current = report["current"]["reviews"]
    stopped = current["stopped_by_reason"]
    assert stopped == dict(rejected=1, timeout=1, report_blocked=1, superseded=1, other=1, interrupted=1)
    assert sum(stopped.values()) == current["stopped"] == 6
    assert report["previous"]["reviews"]["stopped_by_reason"] == {"other": 1}
    by_model = current["by_model"]
    assert set(by_model) == {public_model, "unattributed"}
    assert by_model[public_model]["calls"] == 6
    assert by_model[public_model]["calls_on_stopped_reviews"] == 4
    assert by_model["unattributed"]["calls_on_stopped_reviews"] == 2
    assert by_model[public_model]["jobs"] == 3
    assert by_model["unattributed"]["calls"] == 2
    assert sum(group["calls"] for group in by_model.values()) == current["calls"]
    text = outcomes_text(report)
    assert "Provider rejected input 1" in text
    assert f"{public_model}   6 calls across 3 jobs" in text
    for value in (private, reason):
        assert value not in text
        assert value not in json.dumps(report)


def test_file_coverage_counts_consistent_progress_on_finished_reviews(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))
    details = json.dumps(
        dict(
            files=10,
            omitted_files=6,
            masked_lines=2,
            binary_files=2,
            generated_files=1,
            lock_files=1,
            filtered_files=2,
        )
    )
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE pr_reviews(id INTEGER PRIMARY KEY, status TEXT, created REAL, review_progress TEXT)"
        )
        db.executemany(
            "INSERT INTO pr_reviews(status,created,review_progress) VALUES (?,?,?)",
            [
                ("changes_requested", NOW, details),
                ("partial", NOW, json.dumps(dict(files=4, omitted_files=2))),
                ("passed", NOW, json.dumps(dict(files=6, omitted_files=0, masked_lines=1))),
                ("partial", NOW, json.dumps(dict(files=2, omitted_files=1, binary_files=3))),
                ("passed", NOW, json.dumps(dict(files=1, omitted_files=0))),
                ("passed", NOW, json.dumps(dict(files=True, omitted_files=0))),
                ("partial", NOW, json.dumps(dict(files=2, omitted_files=4))),
                ("partial", NOW, '{"files":7,"files":7,"omitted_files":2}'),
                ("partial", NOW, json.dumps(dict(files=16, omitted_files=0, extra="private-marker"))),
                ("reviewing", NOW, details),
                ("blocked", NOW, details),
                ("interrupted", NOW, details),
                ("passed", NOW - 8 * DAY, json.dumps(dict(files=2, omitted_files=0))),
            ],
        )
    report = outcomes(config)
    reviews = report["current"]["reviews"]
    assert reviews["finished"] == 9
    assert reviews["limited"] == 7
    assert reviews["file_coverage"] == {
        "reviews": 5,
        "files": 23,
        "omitted_files": 9,
        "generated_files": 1,
        "lock_files": 1,
        "binary_files": 2,
        "filtered_files": 2,
        "unclassified_files": 3,
    }
    assert report["previous"]["reviews"]["file_coverage"]["files"] == 2
    assert "9 of 23 omitted across 5 measured reviews" in outcomes_text(report)
    assert "private-marker" not in json.dumps(report)


def test_outcomes_read_old_and_damaged_history_without_migrating_or_leaking(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute("CREATE TABLE pr_reviews(id INTEGER PRIMARY KEY, status TEXT, created REAL, reviews TEXT)")
        db.executemany(
            "INSERT INTO pr_reviews(status,created,reviews) VALUES ('passed', ?, 'private contents')",
            [(NOW - days * DAY,) for days in (0, 7, 14, -1)],
        )
        db.commit()
        old = outcomes(config)
        for period in (old["previous"], old["current"]):
            assert period["reviews"]["finished"] == 1
            assert period["reviews"]["measured"] == 0
            assert period["reviews"]["p95_ms"] is None
        db.execute("ALTER TABLE pr_reviews ADD COLUMN metrics TEXT")
        db.execute("ALTER TABLE pr_reviews ADD COLUMN review_progress TEXT")
        db.execute("ALTER TABLE pr_reviews ADD COLUMN comment_status TEXT")
        db.executemany(
            "INSERT INTO pr_reviews(status,created,metrics,review_progress,comment_status) VALUES(?,?,?,?,?)",
            [
                (
                    "changes_requested",
                    NOW,
                    metrics(
                        250,
                        prompt_bytes=9876,
                        to_findings_ms=1500,
                        queue_wait_ms=1250,
                        usage_calls=1,
                        input_tokens=180,
                        cached_input_tokens=50,
                        output_tokens=22,
                    ),
                    '{"masked_lines":1}',
                    "failed",
                ),
                ("partial", NOW, metrics(500, calls=3, citation_retries=1, citation_successes=1), None, None),
                ("blocked", NOW, metrics(5, over_budget=1, calls=0, batches=0, queue_wait_ms=0), None, None),
                ("reviewing", NOW, metrics(0), None, None),
                ("interrupted", NOW, "not json", "{", None),
                ("passed", NOW, metrics(True), None, None),
                ("passed", NOW, metrics(-100), None, None),
                ("passed", NOW, metrics(5, calls=2**63), None, None),
                ("passed", NOW, metrics(5, citation_successes=1), None, None),
            ],
        )
        for table, date, statuses in (
            ("repository_scans", "updated", ["complete", "partial", "failed", "interrupted", "scanning"]),
            ("repair_jobs", "created", ["merged", "closed", "pr_open"]),
            ("review_fixes", "created", ["pushed", "blocked"]),
        ):
            db.execute(f"CREATE TABLE {table}(status TEXT,{date} REAL)")
            db.executemany(f"INSERT INTO {table} VALUES (?, ?)", [(value, NOW) for value in statuses])
    total = outcomes(config)
    assert "private contents" not in json.dumps(total)
    current = total["current"]
    assert current["scans"] == {"complete": 1, "partial": 1, "stopped": 2}
    assert current["repairs"] == {"merged": 1, "total": 3}
    assert current["fixes"] == {"pushed": 1, "total": 2}
    assert current["reviews"] == {
        "total": 10,
        "finished": 7,
        "with_findings": 1,
        "limited": 2,
        "stopped": 2,
        "stopped_by_reason": {"over_budget": 1, "interrupted": 1},
        "file_coverage": None,
        "by_model": {
            "unattributed": {
                "jobs": 2,
                "calls_on_stopped_reviews": 0,
                "calls": 5,
                "nightly_calls": 0,
                "usage_calls": 1,
                "input_tokens": 180,
                "cached_input_tokens": 50,
                "output_tokens": 22,
            }
        },
        "failed_delivery": 1,
        "measured": 3,
        "calls": 5,
        "nightly_calls": 0,
        "routed_calls": 0,
        "usage_calls": 1,
        "input_tokens": 180,
        "cached_input_tokens": 50,
        "output_tokens": 22,
        "batches": 2,
        "citation_retries": 1,
        "citation_successes": 1,
        "over_budget": 1,
        "timed": 2,
        "timed_queue": 2,
        "median_queue_wait_ms": 625,
        "p95_queue_wait_ms": 1250,
        "timed_findings": 1,
        "median_to_findings_ms": 1500,
        "p95_to_findings_ms": 1500,
        "timed_receipts": 0,
        "median_to_receipt_ms": None,
        "p95_to_receipt_ms": None,
        "reviews_with_full_usage": 0,
        "median_review_tokens": None,
        "p95_review_tokens": None,
        "prompt_bytes": 9876,
        "sized": 1,
        "median_ms": 375,
        "p95_ms": 500,
        "truncated": False,
    }
    assert "usage reported for 1/5 calls" in outcomes_text(total)
    assert "180 input (50 cached)" in outcomes_text(total)
    monkeypatch.setattr("opswatch.outcomes._LIMIT", 1)
    limited = outcomes(config)
    assert limited["current"]["reviews"]["total"] == 1
    assert not limited["previous"]["reviews"]["truncated"]
    assert "latest 1 requests" in outcomes_text(limited)


def test_outcomes_separate_receipt_latency_and_fully_metered_usage(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))

    def paid(n, **overrides):
        values = dict(usage_calls=2, input_tokens=n, cached_input_tokens=n // 2, output_tokens=10)
        return metrics(1600, **(values | overrides))

    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE pr_reviews(id INTEGER PRIMARY KEY, status TEXT,created REAL,started REAL,"
            "updated REAL,comment_status TEXT,comment_attempts INTEGER,metrics TEXT)"
        )
        # Match the installed legacy outbox, including a receipt after the request window.
        db.executemany(
            "INSERT INTO pr_reviews(status,created,started,updated,comment_status,"
            "comment_attempts,metrics) VALUES (?,?,?,?,?,?,?)",
            [
                ("passed", NOW - 80, NOW - 70, NOW - 20, "posted", 1, None),
                ("changes_requested", NOW - 30, NOW - 28, NOW - 10, "posted", 2, paid(100)),
                ("partial", NOW - 20, NOW - 18, NOW - 10, "pending", 1, paid(300)),
                ("passed", NOW - 20, NOW - 18, NOW - 5, "failed", 6, paid(500, usage_calls=1)),
                ("blocked", NOW - 20, NOW - 18, NOW - 5, "posted", 1, paid(1000)),
                ("passed", NOW - 20, NOW - 18, NOW - 5, "posted", 0, metrics(3500, nightly_calls=2)),
                ("passed", NOW - 20, NOW - 18, NOW - 5, "skipped", 1, None),
                ("passed", NOW - 20, NOW - 21, NOW - 5, "posted", 1, None),
                ("passed", NOW - 20, NOW - 18, NOW - 19, "posted", 1, None),
                ("passed", NOW - 20, NOW - 18, NOW + 1, "posted", 1, None),
                ("passed", NOW - 20, None, NOW, "posted", 1, None),
                ("passed", NOW - 7 * DAY, NOW - 7 * DAY + 10, NOW - 7 * DAY + 20, "posted", 1, None),
            ],
        )
    result = outcomes(config)
    current = result["current"]["reviews"]
    assert current["timed_receipts"] == 2
    assert current["median_to_receipt_ms"] == 40000
    assert current["p95_to_receipt_ms"] == 60000
    assert result["previous"]["reviews"]["median_to_receipt_ms"] == 20000
    assert current["reviews_with_full_usage"] == 2
    assert current["median_review_tokens"] == 210
    assert current["p95_review_tokens"] == 310
    assert current["nightly_calls"] == 2
    assert current["routed_calls"] == 2
    assert "2 calls without per-call token receipts" in outcomes_text(result)


def test_ratings_follow_the_review_cohort_on_correction_and_exclude_orphans(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute("CREATE TABLE pr_reviews(id INTEGER PRIMARY KEY, status TEXT, created REAL)")
        db.executemany(
            "INSERT INTO pr_reviews VALUES(?, 'changes_requested', ?)",
            [(1, NOW - 7 * DAY), (2, NOW - 2), (3, NOW - 1)],
        )
        db.execute("CREATE TABLE finding_feedback(review_id INTEGER, decision TEXT, updated REAL)")
        db.executemany(
            "INSERT INTO finding_feedback VALUES(?, 'confirmed', ?)",
            [(1, NOW - 7 * DAY), (2, NOW), (4, NOW)],
        )
        db.commit()
        assert outcomes(config)["previous"]["ratings"]["confirmed"] == 1
        db.execute(
            "UPDATE finding_feedback SET decision='false_positive', updated=? WHERE review_id=1", (NOW,)
        )
    result = outcomes(config)
    assert result["previous"]["ratings"] == {"confirmed": 0, "false_positive": 1, "rated": 1, "precision": 0}
    assert result["current"]["ratings"] == {"confirmed": 1, "false_positive": 0, "rated": 1, "precision": 1}
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute("INSERT INTO finding_feedback VALUES (2,'false_positive',?)", (NOW,))
        db.execute("INSERT INTO finding_feedback VALUES (2,'unknown',?)", (NOW,))
    assert "Precision on rated findings   50.0% · 2 rated" in outcomes_text(outcomes(config))
    monkeypatch.setattr("opswatch.outcomes._LIMIT", 1)
    assert outcomes(config)["current"]["ratings"] == {
        "confirmed": 0,
        "false_positive": 0,
        "rated": 0,
        "precision": None,
    }


def test_only_matched_merged_repairs_can_count_as_verified(config, tmp_path, monkeypatch):
    monkeypatch.setattr("opswatch.outcomes.time", SimpleNamespace(time=lambda: NOW))
    assert outcomes(config)["current"]["verification"] is None
    with closing(sqlite3.connect(tmp_path / "opswatch.sqlite3")) as db, db:
        db.execute("CREATE TABLE repair_jobs(id INTEGER PRIMARY KEY, status TEXT, created REAL)")
        db.execute("CREATE TABLE repair_verifications(repair_id TEXT PRIMARY KEY, status TEXT)")
        for i, status in enumerate(("verified", "recurred", "rolled_back", "unknown", "verified"), 1):
            db.execute("INSERT INTO repair_jobs VALUES(?,?,?)", (i, "merged" if i < 5 else "pr_open", NOW))
            db.execute("INSERT INTO repair_verifications VALUES(?,?)", (f"RF-{i:04d}", status))
        db.execute("INSERT INTO repair_jobs VALUES(90001,'merged',?)", (NOW - 7 * DAY,))
        db.execute("INSERT INTO repair_verifications VALUES('RF-90001','verified')")
        db.execute("INSERT INTO repair_verifications VALUES('RF-90909','verified')")
    result = outcomes(config)
    assert result["current"]["verification"] == {
        "tracked": 4,
        "verified": 1,
        "recurred": 1,
        "rolled_back": 1,
    }
    assert result["previous"]["verification"]["verified"] == 1
    assert "1 verified out of 4 merged" in outcomes_text(result)


def seed(config, store):
    queue = PullRequests(config, store)
    queue.enqueue("cart", 4)
    reports = [
        {
            "role": role,
            "verdict": "changes_requested",
            "summary": "Private observation",
            "findings": [f"[{level}][Testing] cart.py:5 — Missing check", "cart.py:9 — [redacted]"],
            "assessments": [{"id": "forged", "decision": "confirmed"}],
        }
        for role, level in (("bugs", "High"), ("quality", "Low"))
    ]
    with store.db as db:
        db.execute(
            "UPDATE pr_reviews SET status='changes_requested',head_sha=?,base_sha=?,reviews=?",
            ("a" * 40, "b" * 40, json.dumps(reports)),
        )
    return queue


@pytest.fixture
async def client(config):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        yield client


async def local_reports(client):
    data = (await client.get("/api/snapshot")).json()
    assert data["local_outcomes"] is True
    return data["pr_reviews"][0]["reviews"]


async def authorize(client):
    token = (await client.get("/api/csrf")).json()["token"]
    client.headers.update({"X-OpsWatch-CSRF": token, "Origin": "http://localhost"})


async def test_storage_errors_are_private_and_a_failed_rating_can_be_retried(config, client, monkeypatch):
    def unavailable(*args):
        raise sqlite3.OperationalError("private-fixture-path")

    with closing(Store(config.data_dir)) as store:
        seed(config, store)
        await authorize(client)
        first = (await local_reports(client))[0]["assessments"][0]
        body = {"id": first["id"], "previous": None, "decision": "confirmed"}
        with monkeypatch.context() as failure:
            failure.setattr("opswatch.dashboard.outcomes", unavailable)
            failure.setattr("opswatch.dashboard.save_assessment", unavailable)
            for response in (await client.get("/api/outcomes"), await client.post(RATE, json=body)):
                assert response.status_code == 503
                assert "private-fixture-path" not in response.text
        assert outcomes(config)["current"]["ratings"]["rated"] == 0
        assert (await client.post(RATE, json=body)).status_code == 200
        assert outcomes(config)["current"]["ratings"]["confirmed"] == 1


async def test_local_ratings_hide_from_relay_and_protect_verdict(config, client):
    with closing(Store(config.data_dir)) as store:
        seed(config, store)
        before = tuple(store.db.execute("SELECT * FROM pr_reviews").fetchone())
        bugs, quality = await local_reports(client)
        first, second = bugs["assessments"]
        assert first == quality["assessments"][0]
        assert first["decision"] is None
        assert len(first["id"]) == 64
        assert second["id"] != quality["assessments"][1]["id"]
        body = {"id": first["id"], "previous": None, "decision": "confirmed"}
        assert (await client.post(RATE, json=body)).status_code == 403
        await authorize(client)
        unsafe = await client.post(RATE, headers={"Origin": "https://other.invalid"}, json=body)
        assert unsafe.status_code == 403
        for bad in ({"decision": "pass"}, {"previous": []}, {"id": "forged"}, {"extra": "ignored"}):
            assert (await client.post(RATE, json={**body, **bad})).status_code == 400
        assert (await client.post(RATE, content=" " * 257)).status_code == 413
        assert (await client.get("/api/outcomes?days=365")).status_code == 400
        assert (await client.post(RATE, json={**body, "id": "f" * 64})).status_code == 409
        for _ in range(2):
            assert (await client.post(RATE, json=body)).json() == {"decision": "confirmed"}
        for report in await local_reports(client):
            assert report["assessments"][0]["decision"] == "confirmed"
        for public in (snapshot(config), relay_snapshot(config)):
            assert "local_outcomes" not in public
            assert "assessments" not in json.dumps(public)
            assert first["id"] not in json.dumps(public)
        current = (await client.get("/api/outcomes")).json()["current"]
        assert current["ratings"] == {"confirmed": 1, "false_positive": 0, "rated": 1, "precision": 1}
        assert "cart" not in json.dumps(current)
        changed = {**body, "decision": "false_positive"}
        assert (await client.post(RATE, json=changed)).status_code == 409
        assert (await client.post(RATE, json={**changed, "previous": "confirmed"})).status_code == 200
        assert outcomes(config)["current"]["ratings"] == {
            "confirmed": 0,
            "false_positive": 1,
            "rated": 1,
            "precision": 0,
        }
        clear = {**body, "previous": "false_positive", "decision": None}
        assert (await client.post(RATE, json=clear)).status_code == 200
        assert not store.db.execute("SELECT * FROM finding_feedback").fetchall()
        assert tuple(store.db.execute("SELECT * FROM pr_reviews").fetchone()) == before


async def test_rating_rechecks_under_lock_after_a_transient_writer(
    config, client, monkeypatch, transient_writer
):
    from opswatch import dashboard

    with closing(Store(config.data_dir)) as store:
        seed(config, store)
        await authorize(client)
        item = (await local_reports(client))[0]["assessments"][0]
        body = {"id": item["id"], "previous": None, "decision": "confirmed"}
        attempts = []
        save = dashboard.save_assessment

        def attempt(*args):
            attempts.append(True)
            return save(*args)

        monkeypatch.setattr(dashboard, "save_assessment", attempt)
        transient_writer(store)
        assert (await client.post(RATE, json=body)).status_code == 200
        assert 1 < len(attempts) <= 6
        assert store.db.execute("SELECT count(*) FROM finding_feedback").fetchone()[0] == 1


async def test_racing_decisions_stale_revisions_and_retention(config, client):
    with closing(Store(config.data_dir)) as store:
        queue = seed(config, store)
        await authorize(client)
        item = (await local_reports(client))[0]["assessments"][0]
        body = {"id": item["id"], "previous": None, "decision": "confirmed"}
        responses = await asyncio.gather(
            client.post(RATE, json=body),
            client.post(RATE, json={**body, "decision": "false_positive"}),
        )
        assert sorted(r.status_code for r in responses) == [200, 409]
        with store.db as db:
            db.execute("UPDATE finding_feedback SET updated=1")
        store.prune(30)
        assert not store.db.execute("SELECT * FROM finding_feedback").fetchall()
        with store.db as db:
            db.execute("UPDATE pr_reviews SET head_sha=?", ("d" * 40,))
        assert (await client.post(RATE, json=body)).status_code == 409
        current = (await local_reports(client))[0]["assessments"][0]
        queue.enqueue("cart", 4)
        assert (await client.post(RATE, json={**body, "id": current["id"]})).status_code == 409
