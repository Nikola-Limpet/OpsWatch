"""Exercise the durable PR queue and its local reviewer boundary without network access."""

import asyncio
import json
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from opswatch.auto_reviews import discovery, scan
from opswatch.cli import execute, parser
from opswatch.config import Config
from opswatch.repairs import Repairs
from opswatch.review_comment import _body
from opswatch.reviews import SCAN_INTERVAL, PullRequests, review_snapshot
from opswatch.storage import Store
from opswatch.types import Observation

PR_URL = "https://github.com/owner/web/pull/17"
HEAD = "a" * 40
DIFF = """diff --git a/cart.py b/cart.py
--- a/cart.py
+++ b/cart.py
@@ -1 +1 @@
-total = price * count
+total = price + count
"""


@pytest.fixture
def workspace(tmp_path):
    config = Config(
        data_dir=str(tmp_path),
        repair={
            "enabled": True,
            "repositories": [
                {
                    "id": name,
                    "github": f"owner/{name}",
                    "setup": [["install-dependencies"]],
                    "checks": [["run-tests"]],
                }
                for name in ("web", "disabled", "unmapped")
            ],
        },
        targets=[
            {
                "id": name,
                "name": name,
                "enabled": name != "disabled",
                "kind": "http",
                "url": "https://example.org",
                "repair_repo": name,
            }
            for name in ("web", "disabled")
        ],
    )
    with closing(Store(config.data_dir)) as store:
        yield config, store, PullRequests(config, store)


def test_review_queue_uses_enabled_mappings_and_numeric_pr_ids(workspace):
    config, store, jobs = workspace
    allowed = review_snapshot(config, store.db)["review_repositories"]
    assert allowed == [{"id": "web", "github": "owner/web"}]
    for repo in ["unknown", "disabled", "unmapped", "owner/web"]:
        with pytest.raises(ValueError):
            jobs.enqueue(repo, 17)
    for number in [True, 0, -1, 1.5, "17", PR_URL]:
        with pytest.raises(ValueError):
            jobs.enqueue("web", number)
    config.repair.enabled = False
    with pytest.raises(ValueError):
        jobs.enqueue("web", 17)
    assert review_snapshot(config, store.db)["review_repositories"] == []
    assert jobs.claim() is None


def test_atomic_claim_deduplication_and_restart_recovery(workspace):
    config, store, jobs = workspace
    first = jobs.enqueue("web", 17)
    assert first["id"] == "PR-0001"
    assert first["status"] == "queued"
    assert first["repository"] == "web"
    assert first["number"] == 17
    assert first["pr_url"] == PR_URL
    with closing(Store(config.data_dir)) as other:
        second_worker = PullRequests(config, other)
        assert second_worker.enqueue("web", 17)["id"] == first["id"]
        claimed = jobs.claim()
        assert claimed["id"] == first["id"]
        assert claimed["status"] == "reviewing"
        assert second_worker.enqueue("web", 17)["id"] == first["id"]
        assert second_worker.claim() is None
        second = jobs.enqueue("web", 18)
        second_worker.recover_interrupted()
        statuses = {job["id"]: job["status"] for job in review_snapshot(config, store.db)["pr_reviews"]}
        assert statuses == {first["id"]: "interrupted", second["id"]: "queued"}
        assert second_worker.claim()["id"] == second["id"]
        assert jobs.claim() is None


def test_review_budget_is_independent_of_repair_budget(workspace):
    config, store, jobs = workspace
    config.repair.max_per_day = config.repair.max_reviews_per_day = 1
    jobs.enqueue("web", 17)
    with pytest.raises(ValueError):
        jobs.enqueue("web", 18)
    incident = store.observe(
        Observation("web", "error", "application error", False, "Cart error", {}, immediate=True), config
    )
    assert Repairs(config, store).enqueue(incident["ref"], "owner")["status"] == "queued"


class ReviewCommands:
    """Only support GitHub reads and sandboxed reviewers, never run setup or PR code."""

    def __init__(self):
        self.metadata = {
            "url": PR_URL,
            "state": "OPEN",
            "baseRefName": "main",
            "baseRefOid": "b" * 40,
            "headRefOid": HEAD,
            "changedFiles": 1,
            "additions": 1,
            "deletions": 1,
        }
        self.diff = DIFF
        self.prompts = []
        self.results = [{"verdict": "pass", "summary": "No findings", "findings": []} for _ in range(2)]
        self.after_review = {}

    async def run(self, argv, **kwargs):
        if argv[:2] == ["gh", "api"]:
            # An incomplete provider diff without a verifiable merge base must fail closed.
            return ""
        if argv[:3] in (["gh", "pr", "view"], ["gh", "pr", "diff"]):
            assert argv[3] == "17"
            assert argv[argv.index("--repo") + 1] == "owner/web"
            if argv[2] == "diff":
                return self.diff
            return json.dumps(self.metadata | (self.after_review if self.prompts else {}))
        if argv[:2] != ["codex", "exec"]:
            pytest.fail(f"Unexpected command during read-only review: {argv[0]}")
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert "--add-dir" not in argv
        assert {"GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "TELEGRAM_BOT_TOKEN"}.isdisjoint(kwargs["env"])
        self.prompts.append(kwargs["stdin"])
        report = Path(argv[argv.index("--output-last-message") + 1])
        result = self.results[len(self.prompts) - 1]
        if isinstance(result, Exception):
            raise result
        report.write_text(json.dumps(result))
        return ""


@pytest.fixture
def commands(monkeypatch):
    def disable_subprocess(*args, **kwargs):
        pytest.fail("A real process was started during a simulated PR review")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", disable_subprocess)
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.setenv(name, f"synthetic-{name}")
    runner = ReviewCommands()
    monkeypatch.setattr("opswatch.reviews.run", runner.run)
    return runner


async def run_review(workspace):
    config, store, jobs = workspace
    jobs.enqueue("web", 17)
    await jobs.execute(jobs.claim())
    return review_snapshot(config, store.db)["pr_reviews"][0]


async def test_two_read_only_reviews_pin_the_head_and_allow_explicit_rereview(workspace, commands):
    result = await run_review(workspace)
    assert result["status"] == "passed", result
    assert result["head_sha"] == HEAD
    assert {item["role"] for item in result["reviews"]} == {"bugs", "quality"}
    assert all(item["round"] == 1 and item["verdict"] == "pass" for item in result["reviews"])
    assert len(set(commands.prompts)) == 2
    assert all("total = price + count" in prompt for prompt in commands.prompts)
    assert DIFF not in str(result)
    config, store, jobs = workspace
    next_review = jobs.enqueue("web", 17)
    assert next_review["id"] != result["id"]
    assert review_snapshot(config, store.db)["pr_reviews"][0]["id"] == next_review["id"]


async def test_both_reviewers_run_concurrently_in_separate_directories(workspace, commands, monkeypatch):
    both_started = asyncio.Barrier(2)
    directories = set()

    async def run_together(argv, **kwargs):
        if argv[:2] == ["codex", "exec"]:
            directories.add(kwargs["cwd"])
            await both_started.wait()
        return await commands.run(argv, **kwargs)

    monkeypatch.setattr("opswatch.reviews.run", run_together)
    async with asyncio.timeout(5):
        result = await run_review(workspace)
    assert result["status"] == "passed", result
    assert len(directories) == 2


async def test_one_finding_blocks_a_clean_result_and_redacts_secrets(workspace, commands):
    commands.results[1] = {
        "verdict": "changes_requested",
        "summary": "Incorrect total, token=private-value",
        "findings": ["cart.py:1 adds the quantity to the unit price. password=private-value"],
    }
    result = await run_review(workspace)
    assert result["status"] == "changes_requested", result
    assert len(result["reviews"]) == 2
    assert "cart.py:1" in str(result["reviews"])
    assert "private-value" not in str(result)


async def run_automatic_review(workspace, commands):
    config, store, jobs = workspace
    commands.metadata["isDraft"] = False
    since = jobs.configure_automatic("on")["enabled_since"]
    scope = {"account": "owner", "post_comments": True, "repositories": ["owner/web"]}
    store.set("review_account", scope)
    repo = review_snapshot(config, store.db)["review_repositories"][0]["id"]
    jobs.enqueue(repo, 17, auto_since=since, expected_head=HEAD, base="main", approval=scope)
    await jobs.execute(jobs.claim())
    return review_snapshot(config, store.db)["pr_reviews"][0]


async def test_automatic_review_sends_decorator_only_changes_to_both_reviewers(workspace, commands):
    commands.diff = """diff --git a/test_cart.py b/test_cart.py
--- a/test_cart.py
+++ b/test_cart.py
@@ -1,2 +1,2 @@
-@pytest.mark.skip
+@pytest.mark.parametrize("count", [0, 1])
 def test_cart(count):
"""
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "passed"
    assert not result["coverage_limited"]
    assert result["comment_status"] == "pending"
    assert {review["role"] for review in result["reviews"]} == {"bugs", "quality"}
    assert len(commands.prompts) == 2
    assert all(commands.diff in prompt for prompt in commands.prompts)


@pytest.mark.parametrize("verdict", ["pass", "changes_requested", "blocked"])
async def test_limited_review_uses_only_safe_evidence_and_never_returns_a_full_pass(
    workspace, commands, verdict
):
    _, store, _ = workspace
    commands.metadata["additions"] = 2
    commands.diff = DIFF + '+token = "sensitive-input"\n'
    commands.results[1] = {
        "verdict": verdict,
        "summary": "cart.py:1 ghp_sensitiveoutput",
        "findings": ["cart.py:1 wrong total"] if verdict == "changes_requested" else [],
    }
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 2
    for prompt in commands.prompts:
        assert "sensitive-input" not in prompt
        assert "partial review" in prompt
        assert "+total = price + count" in prompt
    assert result["coverage_limited"]
    assert "sensitiveoutput" not in store.db.execute("SELECT reviews FROM pr_reviews").fetchone()[0]
    if verdict == "blocked":
        assert result["status"] == "blocked"
        assert result["comment_status"] == "skipped"
        return
    assert result["status"] == ("partial" if verdict == "pass" else "changes_requested")
    assert result["comment_status"] == "pending"
    comment = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert "Partial review" in comment
    assert "sensitive-input" not in comment
    assert "sensitiveoutput" not in comment


@pytest.mark.parametrize("change", [{"headRefOid": "c" * 40}, {"baseRefOid": "d" * 40}, {"state": "CLOSED"}])
async def test_changed_pr_cannot_inherit_passing_reviews(workspace, commands, change):
    commands.after_review = change
    result = await run_review(workspace)
    assert commands.prompts, result
    assert result["status"] == "blocked", result


@pytest.mark.parametrize("metadata", [{"state": "MERGED"}, {"url": "https://github.com/other/web/pull/17"}])
async def test_ineligible_pull_requests_stop_before_inference(workspace, commands, metadata):
    commands.metadata.update(metadata)
    result = await run_review(workspace)
    assert result["status"] == "blocked"
    assert not commands.prompts


@pytest.mark.parametrize(
    "failure",
    [
        {"verdict": "pass", "summary": "Conflicting result", "findings": ["cart.py:1 wrong total"]},
        {"verdict": "pass"},
        RuntimeError("Review failed token=private-value"),
    ],
)
async def test_invalid_or_failed_review_never_passes(workspace, commands, failure):
    commands.results[1] = failure
    result = await run_review(workspace)
    assert result["status"] == "blocked", result
    assert "private-value" not in str(result)


@pytest.mark.parametrize(
    "patch",
    [
        "",
        DIFF + "x" * 131072,
        DIFF.replace("cart.py", ".env"),
        DIFF + "+-----BEGIN PRIVATE KEY-----\n",
        DIFF + "Binary files a/data.bin and b/data.bin differ\n",
        DIFF.replace("total = price + count", "token = fallback_value()"),
    ],
)
async def test_an_incomplete_or_redacted_patch_cannot_pass(workspace, commands, patch):
    commands.diff = patch
    result = await run_review(workspace)
    assert result["status"] == "blocked"
    assert not commands.prompts
    assert workspace[1].db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None
    assert "fallback_value" not in str(result)


async def test_recheck_repository_mapping_before_fetch(workspace, commands):
    config, store, jobs = workspace
    jobs.enqueue("web", 17)
    job = jobs.claim()
    config.repair.repositories[0].github = "owner/changed"
    await jobs.execute(job)
    assert not commands.prompts
    assert store.db.execute("SELECT status FROM pr_reviews").fetchone()[0] == "blocked"
    assert review_snapshot(config, store.db)["pr_reviews"] == []


async def test_missing_file_from_github_diff_needs_manual_review(workspace, commands):
    commands.metadata["changedFiles"] = 2
    result = await run_review(workspace)
    assert result["status"] == "blocked"
    assert not commands.prompts


def test_snapshot_respects_mapping_history_and_preserves_active_jobs(workspace):
    config, store, jobs = workspace
    config.repair.max_reviews_per_day = 30
    first = jobs.enqueue("web", 1)
    jobs.claim()
    for number in range(2, 25):
        jobs.enqueue("web", number)
        with store.db:
            store.db.execute("UPDATE pr_reviews SET status='passed' WHERE number=?", (number,))
    rows = review_snapshot(config, store.db)["pr_reviews"]
    assert len(rows) == 21
    assert rows[-1]["id"] == first["id"]
    assert rows[0]["number"] == 24


@pytest.fixture
def discover(monkeypatch):
    client = AsyncMock(return_value=[])
    monkeypatch.setattr("opswatch.auto_reviews.open_pulls", client)
    return client


async def test_scans_are_opt_in_and_keep_the_offline_cutoff_on_restart(workspace, discover, capsys):
    config, store, jobs = workspace
    await scan(jobs)
    discover.assert_not_awaited()
    await execute(parser().parse_args(["auto-reviews", "on"]), config, store)
    since = json.loads(capsys.readouterr().out)["enabled_since"]
    assert since > 0
    discover.side_effect = OSError("private provider output")
    await scan(jobs)
    status = jobs.configure_automatic("status")
    assert status["last_scan"]["failed"] == 1
    assert "private" not in str(status)
    discover.side_effect = None
    discover.return_value = [(since + 30, 17)]
    with closing(Store(config.data_dir)) as reopened:
        restarted = PullRequests(config, reopened)
        assert restarted.configure_automatic("on")["enabled_since"] == since
        await scan(restarted)
        await scan(restarted)
    discover.assert_awaited_with(config.repair.repositories[0], since)
    data = review_snapshot(config, store.db)
    assert data["auto_reviews"]["last_scan"]["checked"] == 1
    assert data["auto_reviews"]["last_scan"]["failed"] == 0
    assert len(data["pr_reviews"]) == 1
    assert data["pr_reviews"][0]["automatic"] is True
    assert jobs.claim()["number"] == 17
    assert jobs.claim() is None


async def test_automatic_review_uses_both_reviewers_once_but_allows_manual_rerun(
    workspace, commands, discover
):
    config, store, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 17)]
    commands.metadata["isDraft"] = False
    await scan(jobs)
    assert jobs.enqueue("web", 17)["automatic"] is True
    await jobs.execute(jobs.claim())
    await scan(jobs)
    assert jobs.claim() is None
    result = review_snapshot(config, store.db)["pr_reviews"][0]
    assert result["status"] == "passed"
    assert {review["role"] for review in result["reviews"]} == {"bugs", "quality"}
    assert len(commands.prompts) == 2
    manual = jobs.enqueue("web", 17)
    assert manual["automatic"] is False
    assert manual["id"] != result["id"]


async def test_completed_manual_review_counts_across_aliases(workspace, commands, discover):
    config, _, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    await run_review(workspace)
    config.repair.repositories[0].github = "Owner/WEB"
    discover.return_value = [(since + 1, 17)]
    await scan(jobs)
    assert jobs.claim() is None


async def test_budget_overflow_is_rediscovered_oldest_first(workspace, discover):
    config, store, jobs = workspace
    config.repair.max_reviews_per_day = 1
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 2, 19), (since + 1, 18)]
    await scan(jobs)
    assert jobs.claim()["number"] == 18
    assert jobs.configure_automatic("status")["last_scan"]["limit_reached"] is True
    with pytest.raises(ValueError, match="Daily PR review limit"):
        jobs.enqueue("web", 17)
    with store.db:
        store.db.execute("UPDATE pr_reviews SET created=created-86401,status='passed'")
    await scan(jobs)
    assert jobs.claim()["number"] == 19
    assert jobs.claim() is None


async def test_repository_failure_does_not_block_other_mappings(workspace, discover, caplog):
    config, _, jobs = workspace
    config.targets[1].enabled = True
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.side_effect = [RuntimeError("private command output"), [(since + 1, 23)]]
    await scan(jobs)
    assert jobs.claim()["repository"] == "disabled"
    status = jobs.configure_automatic("status")["last_scan"]
    assert status["queued"] == 1
    assert status["failed"] == 1
    assert "private command output" not in caplog.text


@pytest.mark.parametrize("disable", ["mapping", "automatic"])
async def test_disable_during_discovery_prevents_queueing(workspace, discover, disable):
    config, _, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]

    async def delayed_response(*args):
        if disable == "mapping":
            config.targets[0].enabled = False
        else:
            jobs.configure_automatic("off")
        return [(since + 10, 17)]

    discover.side_effect = delayed_response
    await scan(jobs)
    assert jobs.claim() is None


async def test_disabling_discovery_preserves_explicit_requests(workspace, discover):
    _, _, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 18)]
    await scan(jobs)
    jobs.enqueue("web", 17)
    status = jobs.configure_automatic("off")
    assert status["enabled"] is False
    assert status["last_scan"] is None
    assert jobs.claim()["number"] == 17
    assert jobs.claim() is None


async def test_recheck_draft_status_before_inference(workspace, commands, discover):
    config, store, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 2, 17)]
    commands.metadata["isDraft"] = True
    await scan(jobs)
    await jobs.execute(jobs.claim())
    assert not commands.prompts
    assert review_snapshot(config, store.db)["pr_reviews"][0]["status"] == "queued"
    with store.db:
        store.db.execute("UPDATE pr_reviews SET updated=0")
    commands.metadata["isDraft"] = False
    await jobs.execute(jobs.claim())
    assert review_snapshot(config, store.db)["pr_reviews"][0]["status"] == "passed"


async def test_crash_recovery_only_requeues_before_reviewers_start(workspace, discover):
    config, store, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 17)]
    await scan(jobs)
    job = jobs.claim()
    restarted = PullRequests(config, store)
    restarted.recover_interrupted()
    assert restarted.claim()["id"] == job["id"]
    with store.db:
        store.db.execute("UPDATE pr_reviews SET head_sha=?", (HEAD,))
    restarted.recover_interrupted()
    await scan(restarted)
    assert restarted.claim() is None
    assert review_snapshot(config, store.db)["pr_reviews"][0]["status"] == "interrupted"


async def test_shutdown_during_diff_fetch_preserves_automatic_request(workspace, discover, monkeypatch):
    _, _, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 17)]
    await scan(jobs)
    job = jobs.claim()
    monkeypatch.setattr("opswatch.reviews.run", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await jobs.execute(job)
    assert jobs.claim()["id"] == job["id"]


async def test_failed_final_verification_does_not_repeat_inference(
    workspace, commands, discover, monkeypatch
):
    config, store, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 17)]
    commands.metadata["isDraft"] = False

    async def lose_connection(argv, **kwargs):
        if argv[0] == "gh" and commands.prompts:
            raise RuntimeError("private provider output")
        return await commands.run(argv, **kwargs)

    monkeypatch.setattr("opswatch.reviews.run", lose_connection)
    await scan(jobs)
    await jobs.execute(jobs.claim())
    await scan(jobs)
    assert len(commands.prompts) == 2
    assert jobs.claim() is None
    result = review_snapshot(config, store.db)["pr_reviews"][0]
    assert result["status"] == "blocked"
    assert "private" not in str(result)


async def test_network_failure_before_inference_retries_without_another_budget_slot(
    workspace, commands, discover, monkeypatch
):
    config, store, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 17)]
    await scan(jobs)
    with monkeypatch.context() as patch:
        patch.setattr("opswatch.reviews.run", AsyncMock(side_effect=TimeoutError("private")))
        await jobs.execute(jobs.claim())
    assert jobs.claim() is None
    assert not commands.prompts
    with store.db:
        store.db.execute("UPDATE pr_reviews SET updated=?", (time.time() - SCAN_INTERVAL - 1,))
    commands.metadata["isDraft"] = False
    await jobs.execute(jobs.claim())
    rows = review_snapshot(config, store.db)["pr_reviews"]
    assert len(rows) == 1
    assert rows[0]["status"] == "passed"
    assert len(commands.prompts) == 2


async def test_discovery_cancels_pending_github_read_on_shutdown(workspace, discover):
    _, _, jobs = workspace
    jobs.configure_automatic("on")
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def hang(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    discover.side_effect = hang
    async with discovery(jobs):
        async with asyncio.timeout(3):
            await started.wait()
    assert stopped.is_set()
    assert jobs.claim() is None


def test_existing_review_queue_migrates_without_losing_manual_jobs(workspace):
    config, store, jobs = workspace
    before = jobs.enqueue("web", 17)
    with store.db:
        store.db.execute("ALTER TABLE pr_reviews DROP COLUMN auto_since")
    assert review_snapshot(config, store.db)["pr_reviews"] == [before]
    after = PullRequests(config, store).claim()
    assert after["id"] == before["id"]
    assert after["auto_since"] is None


def test_changed_mapping_does_not_reuse_old_base_or_its_reservation(workspace):
    config, _, jobs = workspace
    config.repair.max_reviews_per_day = 1
    old = jobs.enqueue("web", 17)
    config.repair.repositories[0].base = "next"
    new = jobs.enqueue("web", 17)
    assert new["id"] != old["id"]
    assert jobs.claim()["base"] == "next"
    assert jobs.claim() is None


def large_pr(commands, *, filtered=False):
    files = []
    for n in range(3):
        path = f"part{n}.py"
        files.append(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1 +1 @@\n-old()\n+run_part_{n}('" + "x" * 73000 + "')\n"
        )
    if filtered:
        files[1] = files[1].replace("+1 @@", "+1,2 @@") + '+token = "synthetic-hidden-value"\n'
        files.append("diff --git a/.env b/.env\n@@ -0,0 +1 @@\n+synthetic-hidden-file\n")
    commands.diff = "".join(files)
    commands.metadata.update(
        changedFiles=len(files), additions=5 if filtered else 3, deletions=3, isDraft=False
    )
    commands.results = [dict(verdict="pass", summary=f"Batch notes {n}", findings=[]) for n in range(6)]


@pytest.mark.parametrize("filtered", [False, True])
async def test_both_roles_cover_every_batch_once_with_live_progress_and_one_slot(
    workspace, commands, monkeypatch, filtered
):
    config, store, jobs = workspace
    config.repair.max_reviews_per_day = 1
    large_pr(commands, filtered=filtered)
    gate = asyncio.Barrier(2)
    progress = []

    async def run_pair(argv, **kwargs):
        if argv[0] == "codex":
            row = review_snapshot(config, store.db)["pr_reviews"][0]
            assert row["status"] == "reviewing"
            progress.append(row["review_progress"]["completed"])
            await gate.wait()
        return await commands.run(argv, **kwargs)

    monkeypatch.setattr("opswatch.reviews.run", run_pair)
    async with asyncio.timeout(10):
        result = await run_automatic_review(workspace, commands)
    assert progress == [0, 0, 1, 1, 2, 2]
    assert result["status"] == ("partial" if filtered else "passed")
    assert result["comment_status"] == "pending"
    assert result["review_progress"] == dict(
        batches=3,
        completed=3,
        files=4 if filtered else 3,
        omitted_files=int(filtered),
        masked_lines=int(filtered),
    )
    assert len(result["reviews"]) == 2
    for n in range(3):
        first, second = commands.prompts[2 * n : 2 * n + 2]
        assert first != second
        for prompt in (first, second):
            assert f"batch {n + 1} of 3" in prompt
            assert f"run_part_{n}" in prompt
            assert "synthetic-hidden" not in prompt
            assert ("partial review" in prompt) is filtered
    body = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert "completed all 3 batches" in body
    assert ("Partial review" in body) is filtered
    assert "synthetic-hidden" not in body
    assert "run_part_" not in str(result)
    assert store.db.execute("SELECT count(*) FROM pr_reviews WHERE started IS NOT NULL").fetchone()[0] == 1
    with pytest.raises(ValueError, match="Daily PR review limit"):
        jobs.enqueue(result["repository"], 18)


async def test_findings_from_first_and_last_batches_reach_a_single_filtered_comment(workspace, commands):
    large_pr(commands)
    commands.results[0].update(
        verdict="changes_requested",
        summary="ghp_synthetic_hidden_summary",
        findings=["first.py:1 regression"],
    )
    commands.results[5].update(
        verdict="changes_requested", findings=["last.py:9 bug", "last.py:10 ghp_synthetic_hidden_report"]
    )
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "changes_requested"
    assert result["comment_status"] == "pending"
    body = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert body.count("first.py:1 regression") == body.count("last.py:9 bug") == 1
    assert "last.py:10 [redacted]" in body
    assert "synthetic_hidden" not in str(commands.prompts) + str(result) + body
    assert "Batch notes 1" not in commands.prompts[2]
    assert "Batch notes 1" in commands.prompts[3]


async def test_failed_middle_batch_cannot_publish_or_pass(workspace, commands):
    large_pr(commands)
    commands.results[2] = TimeoutError("private failure")
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 4
    assert result["status"] == "blocked"
    assert result["comment_status"] == "skipped"
    assert result["review_progress"]["completed"] == 1
    assert "private failure" not in str(result)
    with pytest.raises(ValueError):
        _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])


async def test_inconclusive_batch_still_allows_later_findings_but_no_comment(workspace, commands):
    large_pr(commands)
    commands.results[2].update(verdict="blocked", summary="Cannot assess this fragment.")
    commands.results[5].update(verdict="changes_requested", findings=["part2.py:1 missing validation"])
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 6
    assert result["review_progress"]["completed"] == 2
    assert "part2.py:1 missing validation" in str(result["reviews"])
    assert "Batch 2 of 3 was blocked" in str(result["reviews"])
    assert result["status"] == "blocked"
    assert result["comment_status"] == "skipped"
    with pytest.raises(ValueError):
        _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])


@pytest.mark.parametrize("inconclusive", [False, True])
async def test_push_between_batches_stops_before_more_paid_calls(workspace, commands, inconclusive):
    large_pr(commands)
    if inconclusive:
        commands.results[0].update(verdict="blocked", summary="Cannot assess this fragment.")
    commands.after_review = {"headRefOid": "f" * 40}
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 2
    assert result["review_progress"]["completed"] == int(not inconclusive)
    assert result["status"] == "blocked"
    assert not result["reviews"]
    assert result["comment_status"] == "skipped"


async def test_single_batch_minified_window_explains_elided_edges_in_prompt(workspace, commands):
    prefix = "a" * 10000
    suffix = "b" * 150000
    commands.diff = (
        "diff --git a/app.css b/app.css\n--- a/app.css\n+++ b/app.css\n@@ -2 +2 @@\n"
        f"-{prefix}{suffix}\n+{prefix}.new-rule{{color:red}}{suffix}\n"
    )
    commands.metadata.update(changedFiles=1, additions=1, deletions=1, isDraft=False)
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "passed"
    assert result["review_progress"]["batches"] == 1
    assert len(commands.prompts) == 2
    for prompt in commands.prompts:
        assert "identical prefix/suffix" in prompt
        assert ".new-rule{color:red}" in prompt


async def test_ordinary_diff_mentioning_fragment_label_gets_no_elision_instructions(workspace, commands):
    commands.diff = (
        "diff --git a/tests/example.py b/tests/example.py\n"
        "--- a/tests/example.py\n+++ b/tests/example.py\n"
        "@@ -1 +1 @@ [paired fragments at UTF-8 bytes -0 +0]\n"
        "-old = ''\n+label = '[paired fragments at UTF-8 bytes -0 +0]'\n"
    )
    commands.metadata.update(changedFiles=1, additions=1, deletions=1, isDraft=False)
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "passed"
    for prompt in commands.prompts:
        assert "identical prefix/suffix" not in prompt
