"""Account-wide discovery is independent of the repair allowlist and of GitHub writes."""

import asyncio
import json
import time
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest

from opswatch.account_reviews import _reserve, enable_account
from opswatch.auto_reviews import scan
from opswatch.cli import execute, parser
from opswatch.config import Config
from opswatch.dashboard import snapshot
from opswatch.owned_pulls import Pull
from opswatch.review_fetch import Revision
from opswatch.review_worker import deliver_one, serve
from opswatch.reviews import PullRequests, review_snapshot
from opswatch.storage import Store

FIRST = "owner/first"
OTHER = "owner/another"
PR = "https://github.com/owner/first/pull/10"
LINK = PR + "#pullrequestreview-123"
OLD = "a" * 40
NEW = "b" * 40
BASE = "c" * 40


def head(number=10, sha=NEW, *, draft=False, old=False):
    created = time.time() - 600 if old else time.time() + 5
    return Pull(number, created, draft, sha, "release/next")


@pytest.fixture
async def account(tmp_path, monkeypatch):
    config = Config(data_dir=str(tmp_path))
    repos = {FIRST: [head(sha=OLD, old=True)], OTHER: []}
    query = AsyncMock(return_value=("owner", repos))
    monkeypatch.setattr("opswatch.account_reviews.inventory", query)
    with closing(Store(config.data_dir)) as store:
        jobs = PullRequests(config, store)
        await enable_account(jobs, "owner", True)
        yield jobs, repos, query


def public(jobs):
    return review_snapshot(jobs.config, jobs.db)


def set_head(repos, sha=NEW, draft=False):
    repos[FIRST] = [head(sha=sha, old=True, draft=draft)]


@pytest.fixture
def publisher(monkeypatch):
    send = AsyncMock(return_value=LINK)
    monkeypatch.setattr("opswatch.review_worker.publish_review", send)
    return send


@pytest.fixture
def reviewer(monkeypatch):
    async def read(argv, **kwargs):
        assert argv[0] == "gh"
        if argv[2] == "diff":
            return "diff --git a/cart.py b/cart.py\n@@ -1 +1 @@\n-a\n+b\n"
        return json.dumps(
            dict(
                url=PR,
                state="OPEN",
                isDraft=False,
                baseRefName="release/next",
                baseRefOid=BASE,
                headRefOid=NEW,
                changedFiles=1,
                additions=1,
                deletions=1,
            )
        )

    monkeypatch.setattr("opswatch.reviews.run", read)

    async def perform(*args, before_start, **kwargs):
        before_start()
        return [
            dict(role=role, round=1, verdict="pass", summary="Reviewed", findings=[])
            for role in ("bugs", "quality")
        ]

    review = AsyncMock(side_effect=perform)
    monkeypatch.setattr("opswatch.reviews.review_patch", review)
    return review


async def test_account_scan_ignores_initial_heads_and_does_not_authorize_repairs(account):
    jobs, repos, _ = account
    await scan(jobs)
    assert jobs.claim() is None
    data = snapshot(jobs.config)
    assert data["auto_reviews"]["account"] == "owner"
    assert data["auto_reviews"]["post_comments"] is True
    assert len(data["review_repositories"]) == 2
    assert jobs.destinations() == []
    assert jobs.config.repair.enabled is False
    set_head(repos, draft=True)
    await scan(jobs)
    assert jobs.claim() is None
    set_head(repos)
    await scan(jobs)
    assert jobs.claim()["expected_head"] == NEW
    assert jobs.claim() is None


def test_idle_reservation_does_not_read_review_history():
    jobs = Mock()
    assert _reserve(jobs, [], 0, {}) == (0, 0)
    jobs.db.execute.assert_not_called()
    jobs.recorded.assert_not_called()


async def test_new_repo_and_new_pr_caught_after_offline_scan(account):
    jobs, repos, query = account
    repos["owner/recent"] = [head(42)]
    query.side_effect = ValueError("private response")
    await scan(jobs)
    assert jobs.claim() is None
    assert public(jobs)["auto_reviews"]["last_scan"]["failed"] == 2
    query.side_effect = None
    restarted = PullRequests(jobs.config, jobs.store)
    await scan(restarted)
    job = restarted.claim()
    assert job["github"] == "owner/recent"
    assert job["number"] == 42
    assert job["base"] == "release/next"
    assert job["publish"] == 1
    assert len(public(jobs)["review_repositories"]) == 3


async def test_automatic_review_commits_result_before_one_pinned_delivery(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    assert reviewer.await_args.args[3] == {}
    row = public(jobs)["pr_reviews"][0]
    assert row["comment_status"] == "pending"
    assert row["head_sha"] == NEW
    restarted = PullRequests(jobs.config, jobs.store)
    await deliver_one(restarted)
    await scan(restarted)
    await deliver_one(restarted)
    assert restarted.claim() is None
    publisher.assert_awaited_once()
    assert publisher.await_args.args[:4] == ("owner", FIRST, 10, NEW)
    result = public(jobs)["pr_reviews"][0]
    assert result["comment_url"] == LINK
    assert result["comment_status"] == "posted"
    assert result["status"] == "passed"
    set_head(repos, "f" * 40)
    await scan(jobs)
    assert jobs.claim()["expected_head"] == "f" * 40


@pytest.mark.parametrize(
    "column,value",
    [
        ("reviews", "{"),
        ("reviews", "null"),
        ("reviews", '["private fragment"]'),
        ("review_progress", '{"batches":1}'),
        ("review_progress", "[]"),
    ],
)
async def test_damaged_delivery_stays_local_and_does_not_block_the_next(
    account, reviewer, publisher, monkeypatch, column, value
):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    with jobs.db as db:
        db.execute(f"UPDATE pr_reviews SET {column}=?", (value,))
    await deliver_one(jobs)
    publisher.assert_not_called()
    item = public(jobs)["pr_reviews"][0]
    assert item["status"] == "blocked"
    assert item["comment_status"] == "skipped"
    assert "unreadable" in item["error"]
    assert "private fragment" not in str(item)
    # Another valid pending job must still be delivered.
    revision = Revision(BASE, "f" * 40, 1, "release/next", 1, 1)
    set_head(repos, revision.head)
    await scan(jobs)
    monkeypatch.setattr(jobs, "_revision", AsyncMock(return_value=revision))
    await jobs.execute(jobs.claim())
    await deliver_one(jobs)
    publisher.assert_awaited_once()
    assert publisher.await_args.args[3] == revision.head


async def test_broken_reviewer_subtask_blocks_one_job_without_replaying_it(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)

    async def broken(*args, before_start, **kwargs):
        before_start()
        raise ExceptionGroup("private review", [TypeError("private response")])

    reviewer.side_effect = broken
    await jobs.execute(jobs.claim())
    await scan(jobs)
    await deliver_one(jobs)
    assert jobs.claim() is None
    reviewer.assert_awaited_once()
    publisher.assert_not_called()
    item = public(jobs)["pr_reviews"][0]
    assert item["status"] == "blocked"
    assert item["comment_status"] == "skipped"
    assert "private" not in str(item)


async def test_quota_keeps_newest_revision_and_preserves_backlog_across_scans(account):
    jobs, repos, _ = account
    jobs.config.repair.max_reviews_per_day = 1
    now = time.time()
    first = Pull(11, now, False, OLD, "main")
    second = Pull(12, now, False, OLD, "main")
    repos[FIRST] = [first, second]
    await scan(jobs)
    assert public(jobs)["auto_reviews"]["last_scan"]["waiting"] == 1
    repos[FIRST] = [head(11, "d" * 40), second]
    await scan(jobs)
    assert jobs.claim()["expected_head"] == "d" * 40
    assert jobs.claim() is None
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET status='passed',created=created-86401")
    await scan(jobs)
    assert jobs.claim()["number"] == 12


async def test_old_reservations_and_delayed_starts_do_not_bypass_the_rolling_limit(account, reviewer):
    jobs, repos, _ = account
    jobs.config.repair.max_reviews_per_day = 1
    set_head(repos)
    await scan(jobs)
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET created=created-90000")
    repos[OTHER] = [head(42)]
    await scan(jobs)
    assert jobs.db.execute("SELECT COUNT(*) FROM pr_reviews").fetchone()[0] == 1
    await jobs.execute(jobs.claim())
    await scan(jobs)
    assert jobs.claim() is None
    reviewer.assert_awaited_once()
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET started=started-86401")
    await scan(jobs)
    assert jobs.claim()["number"] == 42


async def test_superseded_before_inference_releases_slot(account, reviewer):
    jobs, repos, _ = account
    jobs.config.repair.max_reviews_per_day = 1
    set_head(repos, "e" * 40)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    reviewer.assert_not_awaited()
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    reviewer.assert_awaited_once()


async def test_draft_releases_reservation_and_can_be_queued_when_ready(account):
    jobs, repos, _ = account
    jobs.config.repair.max_reviews_per_day = 1
    set_head(repos)
    await scan(jobs)
    set_head(repos, draft=True)
    repos[OTHER] = [head(42)]
    await scan(jobs)
    assert jobs.claim()["number"] == 42
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET status='blocked' WHERE number=42")
    set_head(repos)
    await scan(jobs)
    assert jobs.claim()["number"] == 10


async def test_existing_repository_history_links_to_account_target(account):
    jobs, _, _ = account
    with jobs.db:
        jobs.db.execute(
            "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated) "
            "VALUES('web',?,'main',3,'passed',1,2)",
            (FIRST,),
        )
    result = public(jobs)
    mapped = next(row["id"] for row in result["review_repositories"] if row["github"] == FIRST)
    assert result["pr_reviews"][0]["repository"] == mapped


async def test_limit_rechecked_on_start_after_configuration_change(account, reviewer):
    jobs, repos, _ = account
    set_head(repos)
    repos[OTHER] = [head(42)]
    await scan(jobs)
    await jobs.execute(jobs.claim())
    other = jobs.claim()
    jobs.config.repair.max_reviews_per_day = 1
    with pytest.raises(ValueError, match="Waiting for a review slot"):
        jobs._start(other, int(other["id"][3:]), Revision(BASE, NEW, 1, "main", 1, 1), None)
    reviewer.assert_awaited_once()


@pytest.mark.parametrize("disable", [False, True])
async def test_worker_through_to_github_delivery(account, reviewer, monkeypatch, disable):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    actor = {"id": 7, "login": "owner"}
    posts = []

    async def github(env, path, payload=None):
        if path == "user":
            return actor
        if "/reviews?" in path:
            if disable:
                await enable_account(jobs, "owner", False)
                await enable_account(jobs, "owner", True)
            return []
        if path.endswith("/reviews"):
            posts.append(payload)
            return {"id": 123, "user": actor, "state": "COMMENTED", **payload}
        return {
            "number": 10,
            "state": "open",
            "draft": False,
            "head": {"sha": NEW},
            "base": {"ref": "release/next", "sha": BASE, "repo": {"full_name": FIRST}},
        }

    monkeypatch.setattr("opswatch.review_comment._api", github)
    await deliver_one(jobs)
    row = public(jobs)["pr_reviews"][0]
    if disable:
        assert not posts
        assert row["comment_status"] == "skipped"
    else:
        assert len(posts) == 1
        assert posts[0]["commit_id"] == NEW
        assert posts[0]["event"] == "COMMENT"
        assert "Bug review" in posts[0]["body"]
        assert "Code quality" in posts[0]["body"]
        assert row["comment_url"] == LINK


async def test_automatic_revision_is_pinned_before_review(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos, "e" * 40)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    await deliver_one(jobs)
    reviewer.assert_not_awaited()
    publisher.assert_not_awaited()
    assert public(jobs)["pr_reviews"][0]["comment_status"] == "skipped"


async def test_manual_review_stays_local_with_publishing_enabled(account, reviewer, publisher):
    jobs, _, _ = account
    repo = next(r for r in public(jobs)["review_repositories"] if r["github"] == FIRST)
    jobs.enqueue(repo["id"], 10)
    await jobs.execute(jobs.claim())
    await deliver_one(jobs)
    assert public(jobs)["pr_reviews"][0]["status"] == "passed"
    publisher.assert_not_awaited()
    with pytest.raises(ValueError):
        jobs.enqueue("other-owner/repo", 1)


async def test_transient_delivery_failure_does_not_trigger_another_review(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    publisher.side_effect = [RuntimeError("sensitive message"), LINK]
    await deliver_one(jobs)
    await deliver_one(jobs)
    assert publisher.await_count == 1
    assert "sensitive" not in str(public(jobs))
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET comment_retry_at=0")
    await deliver_one(jobs)
    assert publisher.await_count == 2
    reviewer.assert_awaited_once()
    assert public(jobs)["pr_reviews"][0]["comment_status"] == "posted"


async def test_disable_while_comment_pending_withdraws_delivery(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    jobs.configure_automatic("off")
    await deliver_one(jobs)
    publisher.assert_not_awaited()
    assert jobs.db.execute("SELECT comment_status FROM pr_reviews").fetchone()[0] == "skipped"


async def test_enable_requires_explicit_owner_for_public_comments(account):
    jobs, _, _ = account
    args = parser().parse_args(["auto-reviews", "on", "--post-comments"])
    with pytest.raises(ValueError, match="account"):
        await execute(args, jobs.config, jobs.store)


async def test_review_service_has_its_own_heartbeat_lock_and_shutdown(account, monkeypatch):
    jobs, _, _ = account
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, callback: stopped.set())
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: True)
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as group:
            worker = group.create_task(serve(jobs.config, jobs.store))
            ready = group.create_task(stopped.wait())
            await ready
            await asyncio.sleep(0)
            assert snapshot(jobs.config)["review_worker"]["status"] == "running"
            assert jobs.store.get("repair_heartbeat") is None
            with pytest.raises(BlockingIOError):
                await serve(jobs.config, jobs.store)
            worker.cancel()
    assert snapshot(jobs.config)["review_worker"]["status"] == "not_started"


async def test_pending_deliveries_are_serviced_during_long_reviews(account, monkeypatch):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    reviewing = asyncio.Event()
    delivery = asyncio.Event()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda *args: None)
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: True)

    async def busy(self, job):
        reviewing.set()
        await asyncio.Event().wait()

    async def deliver(requests):
        await reviewing.wait()
        delivery.set()

    monkeypatch.setattr(PullRequests, "execute", busy)
    monkeypatch.setattr("opswatch.review_worker.deliver_one", deliver)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        worker = group.create_task(serve(jobs.config, jobs.store))
        await delivery.wait()
        assert public(jobs)["pr_reviews"][0]["status"] == "reviewing"
        worker.cancel()


async def test_local_publication_revocation_succeeds_offline(account, reviewer, publisher):
    jobs, repos, query = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    query.reset_mock()
    query.side_effect = ValueError("Offline")
    await enable_account(jobs, "OWNER", False)
    query.assert_not_awaited()
    assert not public(jobs)["auto_reviews"]["post_comments"]
    assert public(jobs)["pr_reviews"][0]["comment_status"] == "skipped"
    await deliver_one(jobs)
    publisher.assert_not_awaited()


@pytest.mark.parametrize("reactivate", [False, True])
async def test_stale_scan_cannot_restore_publication_during_reservation(account, reactivate):

    jobs, _, _ = account
    before = jobs.store.get("review_account")
    since = jobs.store.get("auto_review_since")
    await enable_account(jobs, "owner", False)
    if reactivate:
        await enable_account(jobs, "owner", True)
    _reserve(jobs, [(time.time(), FIRST, head())], since, before)
    assert jobs.claim()["publish"] == 0


async def test_withdrawn_unstarted_revision_can_return_after_reactivation(account):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    assert public(jobs)["pr_reviews"][0]["status"] == "queued"
    jobs.configure_automatic("off")
    set_head(repos, OLD)
    await enable_account(jobs, "owner", True)
    set_head(repos)
    await scan(jobs)
    assert jobs.claim()["expected_head"] == NEW
    assert jobs.claim() is None


async def test_disabling_coverage_explicitly_interrupts_manual_account_reviews(account):
    jobs, _, _ = account
    repo = public(jobs)["review_repositories"][0]
    jobs.enqueue(repo["id"], 12)
    jobs.configure_automatic("off")
    assert jobs.claim() is None
    data = public(jobs)
    assert data["review_repositories"] == []
    assert data["pr_reviews"][0]["status"] == "interrupted"
    assert "account coverage was turned off" in data["pr_reviews"][0]["error"]


async def test_pending_delivery_stays_visible_outside_recent_history(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    with jobs.db:
        jobs.db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated) "
            "VALUES('web',?,'main',?,'passed',1,2)",
            [(FIRST, n) for n in range(11, 32)],
        )
    assert public(jobs)["pr_reviews"][-1]["comment_status"] == "pending"
    assert len(public(jobs)["pr_reviews"]) == 21
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET comment_status='failed' WHERE number=10")
    assert public(jobs)["pr_reviews"][-1]["comment_status"] == "failed"
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET comment_status='pending' WHERE number=10")
    await deliver_one(jobs)
    assert len(public(jobs)["pr_reviews"]) == 20


async def test_reopening_preexisting_pr_only_queues_changed_head(account):
    jobs, repos, _ = account
    repos[FIRST] = []
    await scan(jobs)
    set_head(repos, OLD)
    await scan(jobs)
    assert jobs.claim() is None
    repos[FIRST] = []
    await scan(jobs)
    set_head(repos, NEW)
    await scan(jobs)
    assert jobs.claim()["expected_head"] == NEW
    assert jobs.claim() is None


async def test_force_push_back_to_reviewed_head_releases_obsolete_slot(account, reviewer):
    jobs, repos, _ = account
    jobs.config.repair.max_reviews_per_day = 1
    set_head(repos)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    with jobs.db:
        jobs.db.execute("UPDATE pr_reviews SET started=started-86401")
    set_head(repos, "d" * 40)
    await scan(jobs)
    assert public(jobs)["pr_reviews"][0]["status"] == "queued"
    set_head(repos, NEW)
    repos[OTHER] = [head(51)]
    await scan(jobs)
    assert jobs.claim()["number"] == 51
    assert jobs.claim() is None
    reviewer.assert_awaited_once()


async def test_retargeting_queued_pull_refreshes_base_without_restoring_publication(account):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    first_id = public(jobs)["pr_reviews"][0]["id"]
    await enable_account(jobs, "owner", False)
    await enable_account(jobs, "owner", True)
    repos[FIRST] = [Pull(10, time.time() - 600, False, NEW, "release/other")]
    await scan(jobs)
    job = jobs.claim()
    assert job["id"] == first_id
    assert job["base"] == "release/other"
    assert job["publish"] == 0
    assert jobs.claim() is None


@pytest.mark.parametrize("started", [True, False])
async def test_interrupted_review_retries_only_before_inference(account, started):
    jobs, repos, _ = account
    set_head(repos)
    await scan(jobs)
    with jobs.db:
        jobs.db.execute(
            "UPDATE pr_reviews SET status='interrupted',started=?",
            (time.time() if started else None,),
        )
    await scan(jobs)
    if started:
        assert jobs.claim() is None
    else:
        assert jobs.claim()["expected_head"] == NEW


async def test_manual_request_covers_matching_automatic_revision_only_once(account, reviewer, publisher):
    jobs, repos, _ = account
    set_head(repos)
    repo = next(row for row in public(jobs)["review_repositories"] if row["github"] == FIRST)
    manual = jobs.enqueue(repo["id"], 10)
    await scan(jobs)
    assert len(public(jobs)["pr_reviews"]) == 1
    request = jobs.claim()
    assert request["id"] == manual["id"]
    await scan(jobs)
    assert jobs.claim() is None
    await jobs.execute(request)
    await scan(jobs)
    await deliver_one(jobs)
    reviewer.assert_awaited_once()
    publisher.assert_not_awaited()
    assert jobs.claim() is None
    assert public(jobs)["auto_reviews"]["last_scan"]["waiting"] == 0
    set_head(repos, "d" * 40)
    await scan(jobs)
    assert jobs.claim()["publish"] == 1


async def test_reactivated_account_cannot_start_withdrawn_manual_request(account, monkeypatch):
    jobs, _, _ = account
    repo = next(row for row in public(jobs)["review_repositories"] if row["github"] == FIRST)
    jobs.enqueue(repo["id"], 10)
    job = jobs.claim()

    async def fetch(*args):
        jobs.configure_automatic("off")
        await enable_account(jobs, "owner", True)
        return Revision(BASE, NEW, 1, "release/next", 1, 1), "diff --git a/cart.py b/cart.py\n-a\n+b"

    monkeypatch.setattr(jobs, "_fetch_patch", fetch)
    runner = AsyncMock()
    monkeypatch.setattr("opswatch.reviews.run", runner)
    await jobs.execute(job)
    runner.assert_not_awaited()
    row = jobs.db.execute("SELECT status,started FROM pr_reviews").fetchone()
    assert row["status"] == "interrupted"
    assert row["started"] is None


async def test_withdrawal_between_batches_cannot_record_late_progress_or_a_verdict(account, reviewer):
    jobs, _, _ = account
    repo = next(row for row in public(jobs)["review_repositories"] if row["github"] == FIRST)
    jobs.enqueue(repo["id"], 10)

    async def interrupt(*args, before_start, on_progress, **kwargs):
        before_start()
        await on_progress({"batches": 2, "completed": 0})
        jobs.configure_automatic("off")
        await enable_account(jobs, "owner", True)
        await on_progress({"batches": 2, "completed": 1}, check_revision=True)
        pytest.fail("a withdrawn worker continued into the next batch")

    reviewer.side_effect = interrupt
    await jobs.execute(jobs.claim())
    reviewer.assert_awaited_once()
    row = jobs.db.execute("SELECT * FROM pr_reviews").fetchone()
    assert row["status"] == "interrupted"
    assert row["started"] is not None
    assert json.loads(row["review_progress"]) == {"batches": 2, "completed": 0}
    assert json.loads(row["reviews"]) == []
    assert row["comment_status"] != "pending"


async def test_delivery_never_revives_an_older_verdict_after_snapshot_truncation(account):
    jobs, _, _ = account
    with jobs.db:
        jobs.db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,comment_status,created,updated) "
            "VALUES('web',?,'main',?,?,?,1,2)",
            [(FIRST, 10, "changes_requested", "failed"), (FIRST.upper(), 10, "passed", None)]
            + [(FIRST, n, "passed", None) for n in range(11, 32)],
        )
    entries = public(jobs)["pr_reviews"]
    assert len(entries) == 21
    assert entries[-1]["comment_status"] == "failed"
    assert entries[-1]["superseded"]
    assert not entries[0]["superseded"]


async def test_reverting_a_push_restores_the_matching_verdict_even_outside_recent_history(account):
    jobs, repos, _ = account
    second = "d" * 40
    with jobs.db:
        jobs.db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,head_sha,created,updated) "
            "VALUES('web',?,'main',?,?,?,1,2)",
            [(FIRST, 10, "changes_requested", NEW), (FIRST.upper(), 10, "passed", second)],
        )
    set_head(repos, second)
    await scan(jobs)
    assert [r["superseded"] for r in public(jobs)["pr_reviews"]] == [False, True]
    set_head(repos, NEW)
    await scan(jobs)
    assert jobs.claim() is None
    assert [r["superseded"] for r in public(jobs)["pr_reviews"]] == [True, False]
    with jobs.db:
        jobs.db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated) "
            "VALUES('web',?,'main',?,'passed',1,2)",
            [(FIRST, n) for n in range(11, 32)],
        )
    restored = public(jobs)["pr_reviews"][-1]
    assert restored["head_sha"] == NEW
    assert restored["status"] == "changes_requested"
    assert not restored["superseded"]


async def test_failed_delivery_details_are_bounded_without_losing_the_total(account):
    jobs, _, _ = account
    with jobs.db:
        jobs.db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,comment_status,created,updated) "
            "VALUES('web',?,'main',?,'passed','failed',1,2)",
            [(FIRST, n) for n in range(11, 71)],
        )
    data = public(jobs)
    assert data["review_failed_deliveries"] == 60
    assert [row["number"] for row in data["pr_reviews"]] == list(range(70, 50, -1))
    assert jobs.db.execute("SELECT count(*) FROM pr_reviews").fetchone()[0] == 60


async def test_busy_account_scan_commits_heads_reservations_and_receipt_together(account, transient_writer):
    jobs, repos, query = account
    set_head(repos)
    transient_writer(jobs.store)
    await asyncio.wait_for(scan(jobs), 4)
    assert query.await_count == 2  # activation plus a single inventory
    assert jobs.store.get("review_heads")[FIRST + "#10"][0] == NEW
    assert jobs.store.get("auto_review_scan")["queued"] == 1
    assert jobs.claim()["expected_head"] == NEW


async def test_scan_receipt_failure_rolls_back_heads_and_queue(account, monkeypatch):
    import sqlite3

    from opswatch import account_reviews

    jobs, repos, _ = account
    set_head(repos)
    write = account_reviews._write

    def fail(db, name, value):
        if name == account_reviews.SCAN:
            raise sqlite3.OperationalError("disk full")
        write(db, name, value)

    monkeypatch.setattr(account_reviews, "_write", fail)
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        await scan(jobs)
    assert jobs.store.get("review_heads")[FIRST + "#10"][0] == OLD
    assert jobs.claim() is None


async def test_withdrawn_manual_lookup_cannot_update_pr_state(account, monkeypatch):
    jobs, _, _ = account
    repo = next(row for row in public(jobs)["review_repositories"] if row["github"] == FIRST)
    jobs.enqueue(repo["id"], 10)
    job = jobs.claim()

    async def withdraw(*args, **kwargs):
        jobs.configure_automatic("off")
        await enable_account(jobs, "owner", True)
        return json.dumps({"url": PR, "state": "MERGED"})

    monkeypatch.setattr("opswatch.reviews.run", withdraw)
    await jobs.execute(job)
    row = jobs.db.execute("SELECT status,pr_state FROM pr_reviews").fetchone()
    assert row["status"] == "interrupted"
    assert row["pr_state"] is None
