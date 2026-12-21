import asyncio
import json
import time
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from opswatch.account_reviews import ACCOUNT, AUTO_SINCE, account_targets
from opswatch.cli import execute, parser
from opswatch.cloud_bridge import relay_snapshot
from opswatch.config import Config
from opswatch.dashboard import snapshot
from opswatch.health import health_report
from opswatch.repository_scans import RepositoryScans
from opswatch.review_worker import _pulse, serve
from opswatch.reviews import PullRequests
from opswatch.security_scan import ScanFailure
from opswatch.storage import Store

SHA = "b" * 40
REPORT = {
    "head_sha": SHA,
    "status": "partial",
    "files": 12,
    "packages": 12,
    "finding_count": 1,
    "by_kind": {"dependency": 1},
    "by_severity": {"high": 1},
    "findings": [{"kind": "dependency", "path": "private/path", "package": "private-package"}],
    "unresolved_paths": ["private/requirements.txt"],
    "inventory": [{"path": "private/lock", "packages": 12}],
}


@pytest.fixture
def queue(tmp_path):
    config = Config(
        data_dir=str(tmp_path),
        repair={
            "enabled": True,
            "repositories": [
                {"id": "web", "github": "owner/app", "base": "stable", "checks": [["make", "check"]]}
            ],
        },
        targets=[
            {
                "id": "web",
                "name": "Web",
                "url": "https://example.invalid",
                "kind": "http",
                "repair_repo": "web",
            }
        ],
    )
    with closing(Store(config.data_dir)) as store:
        requests = PullRequests(config, store)
        yield config, store, RepositoryScans(requests)


def test_heartbeat_reports_actual_worker_advisory_age_before_a_scan(queue, monkeypatch):
    config, store, scans = queue
    updated = time.time() - 49 * 3600
    monkeypatch.setattr("opswatch.security_scan.database_updated", lambda: updated)
    _pulse(scans.requests)
    # The CLI and dashboard may use a completely different cache.
    monkeypatch.setattr("opswatch.security_scan.database_updated", time.time)
    expected = {"status": "stale", "updated_at": updated}
    assert snapshot(config)["review_worker"]["advisories"] == expected
    assert relay_snapshot(config)["review_worker"]["advisories"] == expected
    scans.enqueue("web")
    assert {"check": "scan-db", "status": "stale"} in health_report(config)["problems"]
    _pulse(scans.requests)
    assert snapshot(config)["review_worker"]["advisories"]["status"] == "current"
    assert all(p["check"] != "scan-db" for p in health_report(config)["problems"])
    store.set("scan_advisories", {"status": "current", "updated_at": "path/to/private/cache"})
    assert relay_snapshot(config)["review_worker"]["advisories"] == {
        "status": "unavailable",
        "updated_at": None,
    }
    store.set("review_heartbeat", time.time() - 600)
    assert snapshot(config)["review_worker"]["advisories"] is None


def test_simultaneous_scan_requests_use_a_single_reservation_and_independent_pr_limits(queue):
    config, store, scans = queue
    config.repair.max_reviews_per_day = 1
    scans.requests.enqueue("web", 1)
    for invalid in ("unknown", "owner/app", "../web"):
        with pytest.raises(ValueError):
            scans.enqueue(invalid)
    job = scans.enqueue("web")
    assert job["id"] == "SC-0001" and job["status"] == "queued" and job["base"] == "stable"
    with closing(Store(config.data_dir)) as other:
        peer = RepositoryScans(PullRequests(config, other))
        assert peer.enqueue("web") == job
        assert scans.claim()["status"] == "preparing" and not peer.claim()
        assert peer.enqueue("web")["id"] == job["id"]
    assert snapshot(config)["repository_scans"][0]["status"] == "preparing"
    assert store.db.execute("SELECT count(*) FROM pr_reviews").fetchone()[0] == 1
    assert len(snapshot(config)["pr_reviews"]) == 1
    scans.recover_interrupted()
    assert snapshot(config)["repository_scans"][0]["status"] == "interrupted"
    assert scans.enqueue("web")["id"] == "SC-0002"


async def test_worker_revalidates_scope_before_fetching_and_saving_and_displays_only_visible_jobs(
    queue, monkeypatch
):
    config, store, scans = queue
    scans.enqueue("web")
    runner = AsyncMock()
    monkeypatch.setattr("opswatch.repository_scans.scan_repository", runner)
    config.targets[0].enabled = False
    await scans.execute(scans.claim())
    runner.assert_not_awaited()
    assert snapshot(config)["repository_scans"] == []
    config.targets[0].enabled = True
    assert snapshot(config)["repository_scans"][0]["status"] == "interrupted"

    async def fake(*, github, base, authorize):
        assert (github, base) == ("owner/app", "stable")
        authorize(SHA)
        job = snapshot(config)["repository_scans"][0]
        assert job["status"] == "scanning" and job["head_sha"] == SHA
        config.targets[0].enabled = False
        return REPORT

    monkeypatch.setattr("opswatch.repository_scans.scan_repository", fake)
    scans.enqueue("web")
    await scans.execute(scans.claim())
    assert (
        store.db.execute("SELECT count(*) FROM repository_scans WHERE report IS NOT NULL").fetchone()[0] == 0
    )
    config.targets[0].enabled = True
    assert snapshot(config)["repository_scans"][0]["status"] == "interrupted"


async def test_account_scan_cannot_restart_under_new_authorization_and_uses_only_owned_repos(
    queue, monkeypatch
):
    config, store, scans = queue
    scope = {"account": "owner", "repositories": ["owner/other", "another/account"], "post_comments": True}
    store.set(ACCOUNT, scope)
    store.set(AUTO_SINCE, 1)
    repo = next(iter(account_targets(scope)))
    with pytest.raises(ValueError):
        scans.enqueue("web")
    assert scans.enqueue(repo)["base"] == ""

    async def changed(*, github, base, authorize):
        assert github == "owner/other" and base == ""
        store.set(AUTO_SINCE, 2)
        authorize(SHA)
        pytest.fail("Expected the worker to stop before analysis")

    monkeypatch.setattr("opswatch.repository_scans.scan_repository", changed)
    await scans.execute(scans.claim())
    assert snapshot(config)["repository_scans"] == []
    job = store.db.execute("SELECT * FROM repository_scans").fetchone()
    assert job["status"] == "interrupted" and not job["head_sha"]
    assert not snapshot(config)["pr_reviews"]


async def test_scans_cli_keeps_private_details_local_and_drops_raw_errors(queue, monkeypatch, capsys):
    config, store, scans = queue

    async def success(*, authorize, **kwargs):
        authorize(SHA)
        return REPORT

    monkeypatch.setattr("opswatch.repository_scans.scan_repository", success)
    await execute(parser().parse_args(["scan-repo", "--repo", "web"]), config, store)
    assert json.loads(capsys.readouterr().out)["id"] == "SC-0001"
    await scans.execute(scans.claim())
    await execute(parser().parse_args(["scans", "sc-0001"]), config, store)
    report = json.loads(capsys.readouterr().out)
    assert report["findings"] == REPORT["findings"] and report["head_sha"] == SHA
    public = relay_snapshot(config)["repository_scans"][0]
    assert "private" not in json.dumps(public)
    assert public["summary_only"] and public["by_severity"] == {"high": 1}
    assert public["finding_count"] == 1 and public["status"] == "partial"
    assert not snapshot(config)["pr_reviews"]
    for error in [RuntimeError("raw failure private"), ScanFailure("Install Bubblewrap.")]:
        runner = AsyncMock(side_effect=error)
        monkeypatch.setattr("opswatch.repository_scans.scan_repository", runner)
        scans.enqueue("web")
        await scans.execute(scans.claim())
        job = snapshot(config)["repository_scans"][0]
        assert job["status"] == "failed" and "private" not in str(job)
        if isinstance(error, ScanFailure):
            assert job["error"] == str(error)


async def test_scan_worker_runs_during_review_and_recovers_on_shutdown(queue, monkeypatch):
    config, store, scans = queue
    scans.requests.enqueue("web", 1)
    scans.enqueue("web")
    entered, scanning = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda *a: None)
    monkeypatch.setattr(loop, "remove_signal_handler", lambda *a: True)

    async def slow_review(self, job):
        entered.set()
        await asyncio.Event().wait()

    async def slow_scan(*, authorize, **kwargs):
        await entered.wait()
        authorize(SHA)
        scanning.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(PullRequests, "execute", slow_review)
    monkeypatch.setattr("opswatch.repository_scans.scan_repository", slow_scan)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        worker = group.create_task(serve(config, store))
        await scanning.wait()
        view = snapshot(config)
        assert view["pr_reviews"][0]["status"] == "reviewing"
        assert view["repository_scans"][0]["status"] == "scanning"
        assert time.time() - store.get("review_heartbeat") < 5
        worker.cancel()
    assert snapshot(config)["repository_scans"][0]["status"] == "interrupted"


async def test_worker_retries_contended_writes_without_replaying_external_calls(queue, monkeypatch):
    from opswatch.review_fetch import Revision

    config, store, scans = queue
    scans.requests.enqueue("web", 1)
    scans.requests.enqueue("web", 2)
    with store.db as db:
        db.execute(
            "UPDATE pr_reviews SET status='passed', publish=1, comment_status='pending' WHERE number=2"
        )
    scans.enqueue("web")
    revision = Revision("a" * 40, SHA, 1, "stable", 1, 0)
    started = {key: asyncio.Event() for key in ("review", "scan", "delivery")}
    finish = asyncio.Event()
    calls = []

    async def pause(name):
        calls.append(name)
        started[name].set()
        await finish.wait()

    async def review(*args, before_start, on_progress, **kwargs):
        before_start()
        await pause("review")
        await on_progress({"completed": 1, "batches": 1, "files": 1, "masked_lines": 0, "omitted_files": 0})
        return [
            dict(role=role, round=1, verdict="pass", summary="Done", findings=[])
            for role in ("bugs", "quality")
        ]

    async def scan(*, authorize, **kwargs):
        authorize(SHA)
        await pause("scan")
        return REPORT

    async def deliver(*args):
        await pause("delivery")
        return "posted", "https://github.com/owner/app/pull/2#pullrequestreview-1"

    monkeypatch.setattr(PullRequests, "_fetch_patch", AsyncMock(return_value=(revision, "patch")))
    monkeypatch.setattr(PullRequests, "_revision", AsyncMock(return_value=revision))
    monkeypatch.setattr("opswatch.reviews.review_patch", review)
    monkeypatch.setattr("opswatch.repository_scans.scan_repository", scan)
    monkeypatch.setattr("opswatch.review_worker._send", deliver)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda *args: None)
    monkeypatch.setattr(loop, "remove_signal_handler", lambda *args: True)
    with closing(Store(config.data_dir)) as other:
        async with asyncio.timeout(8), asyncio.TaskGroup() as group:
            worker = group.create_task(serve(config, store))
            await asyncio.gather(*(event.wait() for event in started.values()))
            other.db.execute("BEGIN IMMEDIATE")
            try:
                finish.set()
                await asyncio.sleep(0.45)
                assert not worker.done()
                assert snapshot(config)["repository_scans"][0]["status"] == "scanning"
            finally:
                other.db.rollback()
            while True:
                view = snapshot(config)
                if (
                    view["repository_scans"][0]["status"] == "partial"
                    and all(job["status"] == "passed" for job in view["pr_reviews"])
                    and any(job["comment_status"] == "posted" for job in view["pr_reviews"])
                ):
                    break
                await asyncio.sleep(0.05)
            worker.cancel()
    assert sorted(calls) == ["delivery", "review", "scan"]
    assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == 10000


async def test_busy_retries_do_not_swallow_permanent_database_errors():
    import sqlite3

    from opswatch.storage import retry_write

    def fail():
        raise sqlite3.OperationalError("no such table")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        await retry_write(fail)


def test_latest_result_per_repository_survives_unrelated_history(queue):
    config, store, scans = queue
    scope = {"account": "owner", "repositories": ["owner/first", "owner/busy"]}
    store.set(ACCOUNT, scope)
    store.set(AUTO_SINCE, 1)
    first, busy = account_targets(scope)
    for repo in [first] + [busy] * 101:
        scans.enqueue(repo)
        with store.db as db:
            db.execute("UPDATE repository_scans SET status='complete' WHERE status='queued'")
    visible = snapshot(config)["repository_scans"]
    assert len(visible) == 21 and visible[-1]["id"] == "SC-0001" and visible[-1]["repository"] == first
    assert visible[0]["repository"] == busy
    assert len({item["id"] for item in visible}) == len(visible)


def test_new_scan_retains_previous_report_outside_recent_window(queue):
    config, store, scans = queue
    scans.enqueue("web")
    with store.db as db:
        db.execute("UPDATE repository_scans SET status='partial',report=?", (json.dumps(REPORT),))
        db.executemany(
            "INSERT INTO repository_scans(repository,github,base,account_since,status,updated) "
            "SELECT repository,github,base,account_since,'failed',0 FROM repository_scans WHERE id=?",
            [(1,)] * 101,
        )
    scans.enqueue("web")
    rows = snapshot(config)["repository_scans"]
    assert [row["status"] for row in rows] == ["queued", *(["failed"] * 19), "partial"]
    assert rows[-1]["id"] == "SC-0001"


def test_empty_repository_does_not_fall_back_to_the_local_directory(monkeypatch):
    from opswatch.cli import main

    monkeypatch.setattr("sys.argv", ["opswatch", "scan-repo", "--repo", ""])
    with pytest.raises(SystemExit, match="nonempty repository"):
        main()


def test_scan_retention_drops_old_branches_but_keeps_current_report(queue):
    config, store, scans = queue
    repo = config.repair.repositories[0]
    for index in range(105):
        repo.base = f"release-{index}"
        scans.enqueue("web")
        with store.db as db:
            db.execute("UPDATE repository_scans SET status='complete',report='{}' WHERE status='queued'")
    assert store.db.execute("SELECT count(*) FROM repository_scans").fetchone()[0] == 100
    for _ in range(101):
        scans.enqueue("web")
        with store.db as db:
            db.execute("UPDATE repository_scans SET status='failed' WHERE status='queued'")
    reports = store.db.execute("SELECT base FROM repository_scans WHERE report IS NOT NULL")
    assert [row[0] for row in reports] == [repo.base]


def test_retention_only_protects_reports_from_the_current_account_generation(queue):
    config, store, scans = queue
    scope = {"account": "owner", "repositories": ["owner/web", "owner/busy"]}
    store.set(ACCOUNT, scope)
    web, busy = account_targets(scope)
    for generation in range(1, 105):
        store.set(AUTO_SINCE, generation)
        scans.enqueue(web)
        with store.db as db:
            db.execute("UPDATE repository_scans SET status='complete',report='{}' WHERE status='queued'")
    for _ in range(101):
        scans.enqueue(busy)
        with store.db as db:
            db.execute("UPDATE repository_scans SET status='failed' WHERE status='queued'")
    scans.enqueue(web)
    assert [
        r[0] for r in store.db.execute("SELECT account_since FROM repository_scans WHERE report IS NOT NULL")
    ] == [104]
    assert any(
        r["repository"] == web and r["status"] == "complete" for r in snapshot(config)["repository_scans"]
    )
