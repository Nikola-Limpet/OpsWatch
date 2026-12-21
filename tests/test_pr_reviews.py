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
from opswatch.nightly_reviews import ReviewRejected
from opswatch.outcomes import outcomes
from opswatch.repairs import Repairs
from opswatch.review_comment import _body, _review
from opswatch.review_report import BatchReport, citation_guide, merge_anchors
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
def workspace(tmp_path, codex_login):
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


CHECKS = {"access": "unaffected", "privacy": "unaffected", "delivery": "unaffected"}


def finding(problem, *, path="cart.py", line=1, side="new", severity="Medium", category="Correctness"):
    return {
        "path": path,
        "line": line,
        "side": side,
        "severity": severity,
        "category": category,
        "problem": problem,
        "fix": "Use the unit price times the quantity.",
        "verify": "Two items at five should total ten.",
    }


class ReviewCommands:
    """Only support GitHub reads and sandboxed reviewers, never run setup or PR code."""

    def __init__(self):
        self.viewer = {"login": "Owner", "id": 123}
        self.metadata = {
            "url": PR_URL,
            "state": "OPEN",
            "baseRefName": "main",
            "baseRefOid": "b" * 40,
            "headRefOid": HEAD,
            "author": {"login": "owner"},
            "commits": [{"oid": HEAD, "authors": [{"login": "OWNER"}]}],
            "changedFiles": 1,
            "additions": 1,
            "deletions": 1,
        }
        self.diff = DIFF
        self.prompts = []
        self.results = [{"verdict": "pass", "summary": "No findings", "findings": []} for _ in range(2)]
        self.after_review = {}

    async def run(self, argv, **kwargs):
        if argv[:3] == ["gh", "api", "user"]:
            return json.dumps(self.viewer)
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
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
        if "security" in schema["required"]:
            result = {"security": CHECKS, **result}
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


def check_stop(workspace, expected):
    config, store, _ = workspace
    raw = store.db.execute("SELECT metrics FROM pr_reviews").fetchone()[0]
    assert json.loads(raw)["stop_reason"] == expected
    assert outcomes(config)["current"]["reviews"]["stopped_by_reason"] == {expected: 1}


async def test_missing_login_never_consumes_a_review_slot(workspace, commands, codex_login):
    codex_login.side_effect = RuntimeError("private-provider-response")
    result = await run_review(workspace)
    assert "codex login" in result["error"]
    assert "private-provider-response" not in str(result)
    assert not commands.prompts and result["status"] == "blocked"
    assert workspace[1].db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None
    check_stop(workspace, "auth")


async def test_rejection_uses_only_a_bounded_reason_and_no_private_model_alias(workspace, commands):
    config, store, _ = workspace
    config.repair.model = "private-team-alias"
    commands.results[0] = ReviewRejected("private-provider-response")
    result = await run_review(workspace)
    assert result["status"] == "blocked"
    check_stop(workspace, "rejected")
    report = outcomes(config)["current"]["reviews"]
    assert report["by_model"]["unattributed"]["calls"] == 2
    assert "private" not in store.db.execute("SELECT metrics FROM pr_reviews").fetchone()[0]
    assert "private" not in json.dumps(report)


async def test_incompatible_diagnosis_model_blocks_only_until_explicitly_configured(
    workspace, commands, codex_login
):
    config, store, _ = workspace
    store.set("agent_model", "claude-opus")
    result = await run_review(workspace)
    assert "repair.model" in result["error"] and not commands.prompts
    codex_login.assert_not_called()
    config.repair.model = "gpt-6.1-sol"
    assert (await run_review(workspace))["status"] == "passed"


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


async def test_long_unicode_report_keeps_problem_correction_and_check_on_dashboard_and_github(
    workspace, commands
):
    issue = finding("Negative stock. " + "ខ" * 1000)
    issue.update(fix="Reserve stock. " + "🍎" * 600, verify="Race two orders. " + "🌱" * 600)
    commands.results[0].update(verdict="changes_requested", findings=[issue])
    result = await run_review(workspace)
    assert result["status"] == "changes_requested"
    rendered = result["reviews"][0]["findings"][0]
    assert len(rendered) <= 600
    assert "cart.py:1 — Negative stock." in rendered
    assert " Fix: Reserve stock." in rendered
    assert " Verify: Race two orders." in rendered
    public = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert "Negative stock." in public
    assert "Reserve stock." in public
    assert "Race two orders." in public


def test_compacting_a_long_finding_never_recovers_redacted_contents():
    issue = finding("Private details " + "x" * 1000 + " token=demo-private-value")
    report = BatchReport.model_validate(
        {"verdict": "changes_requested", "summary": "Review completed.", "findings": [issue]}
    ).record(DIFF)
    assert report["findings"] == ["[Medium][Correctness] cart.py:1 [redacted]"]


async def test_one_finding_blocks_a_clean_result_and_redacts_secrets(workspace, commands):
    commands.results[1] = {
        "verdict": "changes_requested",
        "summary": "Incorrect total, token=private-value",
        "findings": [finding("Adds the quantity to the unit price. password=private-value")],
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
        "findings": [finding("Wrong total")] if verdict == "changes_requested" else [],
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
        check_stop(workspace, "report_blocked")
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
    check_stop(workspace, "ineligible" if "state" in change else "superseded")


@pytest.mark.parametrize("metadata", [{"state": "MERGED"}, {"url": "https://github.com/other/web/pull/17"}])
async def test_ineligible_pull_requests_stop_before_inference(workspace, commands, metadata):
    commands.metadata.update(metadata)
    result = await run_review(workspace)
    assert result["status"] == "blocked"
    assert not commands.prompts


@pytest.mark.parametrize(
    "failure",
    [
        {"verdict": "pass", "summary": "Conflicting result", "findings": [finding("Wrong total")]},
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
    discover.return_value = [(since + 30, 17, 1)]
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
    discover.return_value = [(since + 1, 17, 1)]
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
    discover.return_value = [(since + 1, 17, 1)]
    await scan(jobs)
    assert jobs.claim() is None


async def test_budget_overflow_is_rediscovered_oldest_first(workspace, discover):
    config, store, jobs = workspace
    config.repair.max_reviews_per_day = 1
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 2, 19, 1), (since + 1, 18, 1)]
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
    discover.side_effect = [RuntimeError("private command output"), [(since + 1, 23, 1)]]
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
        return [(since + 10, 17, 1)]

    discover.side_effect = delayed_response
    await scan(jobs)
    assert jobs.claim() is None


async def test_disabling_discovery_preserves_explicit_requests(workspace, discover):
    _, _, jobs = workspace
    since = jobs.configure_automatic("on")["enabled_since"]
    discover.return_value = [(since + 1, 18, 1)]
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
    discover.return_value = [(since + 2, 17, 1)]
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
    discover.return_value = [(since + 1, 17, 1)]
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
    discover.return_value = [(since + 1, 17, 1)]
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
    discover.return_value = [(since + 1, 17, 1)]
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
    discover.return_value = [(since + 1, 17, 1)]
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
        **({"filtered_files": 1} if filtered else {}),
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
    assert "all 3 batches completed" in body
    assert ("Partial review" in body) is filtered
    assert "synthetic-hidden" not in body
    assert "run_part_" not in str(result)
    assert store.db.execute("SELECT count(*) FROM pr_reviews WHERE started IS NOT NULL").fetchone()[0] == 1
    with pytest.raises(ValueError, match="Daily PR review limit"):
        jobs.enqueue(result["repository"], 18)


async def test_reusing_spare_capacity_fits_budget_without_skipping_any_review(workspace, commands):
    config, store, _ = workspace
    config.repair.max_batches_per_review = 2
    large_pr(commands)
    # Each file exceeds half of a batch, but this middle file has two independent hunks.
    commands.diff = commands.diff.replace(
        "run_part_1('" + "x" * 73000 + "')",
        "middle_first('" + "x" * 36500 + "')\n@@ -11 +11 @@\n-old()\n+middle_second('" + "y" * 36500 + "')",
    )
    commands.metadata.update(additions=4, deletions=4)
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "passed"
    assert result["review_progress"]["batches"] == result["review_progress"]["completed"] == 2
    assert len(commands.prompts) == 4
    for index, prompt in enumerate(commands.prompts):
        assert ("run_part_0" in prompt) == ("middle_first" in prompt) == (index < 2)
        assert ("run_part_2" in prompt) == ("middle_second" in prompt) == (index >= 2)
    assert store.db.execute("SELECT count(*) FROM pr_reviews WHERE started IS NOT NULL").fetchone()[0] == 1


async def test_findings_from_first_and_last_batches_reach_a_single_filtered_comment(workspace, commands):
    large_pr(commands)
    # Exercise the same credential pattern at runtime without committing a token-shaped value.
    synthetic = "ghp_" + "synthetic_hidden_"
    commands.results[0].update(
        verdict="changes_requested",
        summary=synthetic + "summary",
        findings=[finding("Regression", path="part0.py")],
    )
    commands.results[5].update(
        verdict="changes_requested",
        findings=[finding("Bug", path="part2.py"), finding(synthetic + "report", path="part2.py")],
    )
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "changes_requested"
    assert result["comment_status"] == "pending"
    body = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert body.count("`part0.py:1` · *Bug review*<br>Regression") == 1
    assert body.count("`part2.py:1` · *Code quality*<br>Bug") == 1
    assert r"`part2.py:1` · *Code quality*<br>\[redacted\]" in body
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
    check_stop(workspace, "timeout")
    with pytest.raises(ValueError):
        _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])


async def test_inconclusive_citation_correction_still_reviews_later_batches(workspace, commands):
    large_pr(commands)
    commands.results[1].update(
        verdict="changes_requested", findings=[finding("Incorrect total.", path="part0.py", line=51)]
    )
    commands.results.insert(2, dict(verdict="blocked", summary="Cannot locate this issue.", findings=[]))
    commands.results[-1].update(
        verdict="changes_requested", findings=[finding("Input is not validated.", path="part2.py")]
    )
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 7
    assert commands.prompts[2].startswith("Citation correction.")
    assert result["review_progress"]["completed"] == 2
    assert "part2.py:1 — Input is not validated." in str(result["reviews"])
    assert result["status"] == "blocked" and result["comment_status"] == "skipped"


async def test_inconclusive_batch_still_allows_later_findings_but_no_comment(workspace, commands):
    large_pr(commands)
    commands.results[2].update(verdict="blocked", summary="Cannot assess this fragment.")
    commands.results[5].update(
        verdict="changes_requested", findings=[finding("Input is not validated.", path="part2.py")]
    )
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 6
    assert result["review_progress"]["completed"] == 2
    assert "part2.py:1 — Input is not validated." in str(result["reviews"])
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


async def test_structured_report_preserves_priority_location_and_security_scope(workspace, commands):
    commands.results[1] = {
        "verdict": "changes_requested",
        "summary": "Check the new receipt.",
        "security": {**CHECKS, "privacy": "finding", "access": "reviewed"},
        "findings": [
            finding("Add a rounding test.", severity="Low", category="Testing"),
            finding("Remove private details from receipts.", severity="High", category="Security"),
        ],
    }
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "changes_requested"
    quality = result["reviews"][1]
    assert quality["security"] == commands.results[1]["security"]
    first, second = quality["findings"]
    assert first.startswith("[High][Security] cart.py:1 — Remove private details")
    assert " Fix: " in first and " Verify: " in first
    assert second.startswith("[Low][Testing]")
    assert "permission checks" in commands.prompts[1] and "lockfiles" in commands.prompts[1]
    assert "permission checks" not in commands.prompts[0]
    body = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert "| Security · Access control | ✅ No findings |" in body
    assert "| Security · Data handling | ⚠️ See findings |" in body
    assert body.index("High · Security") < body.index("Low · Testing")


@pytest.mark.parametrize(
    "change",
    [
        {"security": None},
        {"security": {"access": "reviewed"}},
        {"security": {**CHECKS, "delivery": "incomplete"}},
        {"security": {**CHECKS, "access": "finding"}},
        {"findings": [finding("Unaccounted for.", category="Security")]},
        {"findings": [finding("Invented file.", path="private.py")]},
        {"findings": [finding("Invented line.", line=900)]},
        {"findings": [finding("Invalid category.", category="Other")]},
        {"findings": [finding("Bad severity.", severity="Urgent")]},
        {"findings": [finding("Missing check.") | {"verify": " "}]},
        {"findings": ["legacy raw result"]},
    ],
)
async def test_invalid_or_ungrounded_new_reports_cannot_publish(workspace, commands, change):
    if "findings" in change:
        change["verdict"] = "changes_requested"
    commands.results[1].update(change)
    commands.results.append(dict(commands.results[1]))  # Even a second invalid citation must stay local.
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "blocked"
    assert result["comment_status"] == "skipped"
    assert "private.py" not in str(result)
    assert "legacy raw result" not in str(result)


async def test_incomplete_security_check_explains_block_and_cannot_publish(workspace, commands):
    commands.results[1].update(
        verdict="blocked",
        summary="Access policy evidence is missing.",
        security={**CHECKS, "access": "incomplete"},
    )
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "blocked"
    assert result["reviews"][1]["security"]["access"] == "incomplete"
    assert result["comment_status"] == "skipped"
    with pytest.raises(ValueError):
        _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])


@pytest.mark.parametrize("only_sensitive", [True, False])
async def test_local_credential_warning_contains_only_counts_and_never_clears_pr(
    workspace, commands, only_sensitive
):
    secret = "ghp_" + "synthetic_review_sample"
    commands.diff = DIFF.replace("+total = price + count", f"+{secret}")
    if not only_sensitive:
        commands.diff += "+calculate()\n"
        commands.metadata["additions"] = 2
    result = await run_automatic_review(workspace, commands)
    assert result["review_progress"]["flagged_files"] == 1
    assert result["coverage_limited"]
    assert secret not in str(result) + str(commands.prompts)
    if only_sensitive:
        assert result["status"] == "blocked"
        assert result["comment_status"] == "skipped"
        assert not commands.prompts
        assert workspace[1].db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None
    else:
        assert result["status"] == "partial"
        body = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
        assert "Possible credential material" in body and secret not in body


async def test_quality_scope_combines_each_batch_without_weakening_prior_findings(workspace, commands):
    large_pr(commands)
    commands.results[1].update(
        security={**CHECKS, "privacy": "finding"},
        verdict="changes_requested",
        findings=[finding("Mask contact details.", category="Security", path="part0.py")],
    )
    commands.results[3]["security"] = {**CHECKS, "access": "reviewed", "privacy": "reviewed"}
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "changes_requested"
    assert result["reviews"][1]["security"] == {**CHECKS, "privacy": "finding", "access": "reviewed"}
    assert "Mask contact details." not in commands.prompts[4]


def test_summary_limit_prioritizes_late_high_impact_findings_and_retains_redactions():
    from opswatch.reviewers import _combine

    reports = [
        {"verdict": "changes_requested", "findings": [f"[Low][Testing] f.py:{n} — Missing test."]}
        for n in range(1, 24)
    ]
    hidden = "[High][Security] sensitive.py:4 [redacted]"
    reports.append({"verdict": "changes_requested", "findings": [hidden, hidden]})
    result = _combine(reports, 24, 24)
    assert result["findings"][:2] == [hidden, hidden]
    assert len(result["findings"]) == 20
    assert "Showing 20 of 25" in result["summary"]


async def test_confirmed_diff_sides_reach_the_comment_but_not_the_dashboard(workspace, commands):
    commands.results[0].update(
        verdict="changes_requested", findings=[finding("Removed the product.", side="old")]
    )
    commands.results[1].update(verdict="changes_requested", findings=[finding("Wrong total.")])
    result = await run_automatic_review(workspace, commands)
    _, store, _ = workspace
    saved = json.loads(store.db.execute("SELECT reviews FROM pr_reviews").fetchone()[0])
    assert [record["anchors"] for record in saved] == [{"cart.py:1": "LEFT"}, {"cart.py:1": "RIGHT"}]
    assert "anchors" not in str(result["reviews"])
    _, comments = _review(HEAD, saved, base_sha=commands.metadata["baseRefOid"], inline=True)
    assert [(c["side"], c["line"]) for c in comments] == [("LEFT", 1), ("RIGHT", 1)]


def test_anchor_sides_follow_the_diff_and_conflicts_are_dropped():
    batch = "diff --git a/a.py b/a.py\n@@ -1,0 +1,2 @@\n+one\n+two\n@@ -9 +10,0 @@\n-gone\n"
    report = BatchReport.model_validate(
        {
            "verdict": "changes_requested",
            "summary": "Two",
            "findings": [
                finding("Mislabelled.", path="a.py", line=2, side="old"),
                finding("Deleted.", path="a.py", line=9, side="old"),
            ],
        }
    )
    assert report.record(batch)["anchors"] == {"a.py:2": "RIGHT", "a.py:9": "LEFT"}
    left, right = {"a.py:1": "LEFT"}, {"a.py:1": "RIGHT", "b.py:1": "RIGHT"}
    assert merge_anchors([left, right, left]) == {"b.py:1": "RIGHT"}


async def test_over_budget_pr_reports_cost_before_reserving_a_slot(workspace, commands):
    config, store, _ = workspace
    config.repair.max_batches_per_review = 2
    large_pr(commands)
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "blocked" and result["comment_status"] == "skipped"
    metrics = json.loads(store.db.execute("SELECT metrics FROM pr_reviews").fetchone()[0])
    assert metrics["over_budget"] == 1
    check_stop(workspace, "over_budget")
    assert metrics["batches"] == metrics["calls"] == 0
    assert "3 batches (6 reviewer calls)" in result["error"] and "limit is 2" in result["error"]
    assert result["review_progress"]["completed"] == 0 and not commands.prompts
    assert store.db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None


async def test_generated_assets_use_zero_inference_bytes_and_credential_checks_still_run(workspace, commands):
    marker = "ghp_" + "synthetic_test_only_value"
    generated = {
        "package-lock.json": "unreviewed-lock-content",
        "build/app.min.js": "compiled()",
        "app.css": "x" * 140000,
    }
    for path, data in generated.items():
        commands.diff += f"diff --git a/{path} b/{path}\n@@ -0,0 +1 @@\n+{data} {marker}\n"
    commands.metadata.update(changedFiles=4, additions=4)
    result = await run_automatic_review(workspace, commands)
    progress = result["review_progress"]
    assert result["status"] == "partial" and len(commands.prompts) == 2
    assert progress["omitted_files"] == progress["flagged_files"] == 3
    assert progress["lock_files"] == 1 and progress["generated_files"] == 2
    body = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert "2 generated assets" in body and "1 lockfile" in body and "repository security scan" in body
    assert "configured branch or default HEAD" in body and "reviewed PR commit" in body
    assert f"`opswatch scan-repo . --commit {HEAD}`" in body
    assert all("total = price" in p for p in commands.prompts)
    assert all(
        data not in str(commands.prompts) + str(result) + body for data in [marker, *generated.values()]
    )


async def test_lockfile_only_review_has_a_concrete_next_step_and_no_call(workspace, commands):
    commands.diff = DIFF.replace("cart.py", "ui/pnpm-lock.yaml")
    result = await run_review(workspace)
    assert result["status"] == "blocked" and result["review_progress"]["lock_files"] == 1
    assert "scan the exact commit" in result["error"] and not commands.prompts
    check_stop(workspace, "filtered")


def test_citation_guide_uses_only_visible_lines_and_omits_an_oversized_index():
    patch = (
        "diff --git a/a.py b/a.py\n@@ -8,2 +9,5 @@\n"
        " original\n-before\n+[line omitted]\n+first\n+second\n+third\n"
    )
    guide = citation_guide(patch)
    assert json.loads(guide.splitlines()[-1]) == {"a.py": {"LEFT": [[9, 9]], "RIGHT": [[11, 13]]}}
    assert "before" not in guide
    assert "line omitted" not in guide
    assert not citation_guide("".join(patch.replace("a.py", f"{i}.py") for i in range(200)))


async def test_citation_correction_cannot_swap_security_controls(workspace, commands):
    issue = finding("Unfiltered record in the log.", line=51, category="Security")
    response = {"verdict": "changes_requested", "findings": [issue], "summary": "Private observation."}
    commands.results[1] = {**response, "security": {**CHECKS, "privacy": "finding"}}
    commands.results.append(
        {**response, "findings": [{**issue, "line": 1}], "security": {**CHECKS, "access": "finding"}}
    )
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "blocked"
    assert result["comment_status"] == "skipped"
    assert len(commands.prompts) == 3
    assert "Private observation" not in commands.prompts[2]
    assert issue["problem"] in commands.prompts[2]
    assert "cart.py:51" not in commands.prompts[2]
    assert json.dumps(commands.results[1]["security"]) in commands.prompts[2]
    assert "changed the original findings" in str(result)


async def test_invalid_report_reason_excludes_raw_model_keys_and_values(workspace, commands):
    commands.results[1]["security"] = {"private-field-name": "private-model-data"}
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "blocked"
    assert result["comment_status"] == "skipped"
    assert "security checklist" in str(result)
    assert len(commands.prompts) == 2
    assert "private-field-name" not in str(result)
    assert "private-model-data" not in str(result)
    check_stop(workspace, "invalid_response")


@pytest.mark.parametrize(
    "outcome", ["valid", "dropped", "wrong-category", "substituted", "still-invalid", "disabled", "stale"]
)
async def test_bounded_citation_correction_never_turns_an_invalid_finding_into_a_pass(
    workspace, commands, outcome
):
    config, store, jobs = workspace
    commands.results[1].update(verdict="changes_requested", findings=[finding("Wrong total.", line=51)])
    corrected = {
        "verdict": "changes_requested",
        "summary": "Cited visible line.",
        "findings": [finding("Wrong total.")],
    }
    if outcome == "dropped":
        corrected.update(verdict="pass", findings=[])
    elif outcome == "substituted":
        corrected["findings"][0]["problem"] = "Unrelated defect."
    elif outcome == "wrong-category":
        corrected["findings"][0]["category"] = "Testing"
    elif outcome == "still-invalid":
        corrected["findings"][0]["line"] = 51
    elif outcome == "disabled":
        config.repair.retry_review_citation = False
    elif outcome == "stale":
        commands.after_review = {"headRefOid": "1" * 40}
    commands.results.append(corrected)
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == (2 if outcome in {"stale", "disabled"} else 3)
    if len(commands.prompts) == 3:
        assert commands.prompts[-1].startswith("Citation correction.")
        assert "cart.py:51" not in commands.prompts[-1]
        assert '"cart.py":{"LEFT":[[1,1]],"RIGHT":[[1,1]]}' in commands.prompts[-1]
    assert store.db.execute("SELECT count(*) FROM pr_reviews WHERE started IS NOT NULL").fetchone()[0] == 1
    assert "_citation" not in str(result)
    metrics = json.loads(store.db.execute("SELECT metrics FROM pr_reviews").fetchone()[0])
    assert metrics["calls"] == len(commands.prompts)
    assert metrics["batches"] == 1
    assert metrics["citation_retries"] == int(len(commands.prompts) == 3)
    assert metrics["citation_successes"] == int(outcome == "valid")
    assert metrics["prompt_bytes"] == sum(len(prompt.encode()) for prompt in commands.prompts)
    assert ("to_findings_ms" in metrics) == (outcome == "valid")
    assert metrics["elapsed_ms"] >= 0
    assert "metrics" not in result
    assert "elapsed_ms" not in str(result)
    if outcome == "valid":
        assert result["status"] == "changes_requested" and result["comment_status"] == "pending"
        assert result["review_progress"]["corrections"] == 1
        assert "cart.py:1" in result["reviews"][1]["findings"][0]
    else:
        assert result["status"] == "blocked" and result["comment_status"] == "skipped"


@pytest.mark.parametrize("access", ["finding", "reviewed"])
async def test_citation_correction_preserves_each_security_check(workspace, commands, access):
    checks = {**CHECKS, "access": "finding", "privacy": "finding"}
    issue = finding("Private data exposed.", category="Security", line=51)
    commands.results[1].update(verdict="changes_requested", security=checks, findings=[issue])
    commands.results.append(
        {**commands.results[1], "security": {**checks, "access": access}, "findings": [{**issue, "line": 1}]}
    )
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 3
    assert json.dumps(checks) in commands.prompts[-1]
    if access == "finding":
        assert result["status"] == "changes_requested"
        assert result["reviews"][1]["security"] == checks
    else:
        assert result["status"] == "blocked"
        assert result["comment_status"] == "skipped"


async def test_review_wall_clock_budget_cancels_both_roles_without_repeating_them(
    workspace, commands, monkeypatch
):
    config, store, _ = workspace
    config.repair.review_timeout_seconds = 0.12
    cancelled = []

    async def stalled(argv, **kwargs):
        if argv[0] == "codex":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(kwargs["cwd"])
        return await commands.run(argv, **kwargs)

    monkeypatch.setattr("opswatch.reviews.run", stalled)
    async with asyncio.timeout(5):
        result = await run_automatic_review(workspace, commands)
    assert len(set(cancelled)) == 2
    assert result["status"] == "blocked" and "time limit" in result["error"]
    check_stop(workspace, "timeout")
    assert result["comment_status"] == "skipped" and result["review_progress"]["completed"] == 0
    assert store.db.execute("SELECT started FROM pr_reviews").fetchone()[0]


def test_every_flagged_control_retains_a_visible_security_finding_after_truncation():
    from opswatch.reviewers import _combine, completed_security

    reports = [
        {
            "verdict": "changes_requested",
            "security": {**CHECKS, key: "finding"},
            "findings": [f"[Low][Security] auth.py:{i} — {key}"],
        }
        for i, key in enumerate(CHECKS, 1)
    ]
    reports[0]["security"]["privacy"] = "finding"
    reports[0]["findings"].append(reports.pop(1)["findings"][0])
    reports.extend(
        {
            "verdict": "changes_requested",
            "security": CHECKS,
            "findings": [f"[High][Correctness] app.py:{i} — Issue"],
        }
        for i in range(23)
    )
    result = _combine(reports, len(reports), len(reports))
    assert len(result["findings"]) == 20
    assert {s.split(" — ")[1] for s in result["findings"][-3:]} == set(CHECKS)
    result["role"] = "quality"
    assert set(completed_security([result]).values()) == {"finding"}
    result["findings"] = result["findings"][:-3]
    with pytest.raises(ValueError, match="inconsistent security"):
        completed_security([result])


@pytest.mark.parametrize("field", ["problem", "fix", "verify"])
async def test_citation_retry_never_resends_sensitive_report_text(workspace, commands, field):
    synthetic = "ghp_" + "x" * 36
    issue = finding("Incorrect price", line=51)
    issue[field] = f"Private reviewer text containing {synthetic}."
    commands.results[1].update(verdict="changes_requested", findings=[issue])
    result = await run_automatic_review(workspace, commands)
    assert len(commands.prompts) == 2
    assert result["status"] == "blocked" and result["comment_status"] == "skipped"
    assert synthetic not in str(result) + str(commands.prompts)


def test_security_evidence_from_the_same_batch_survives_the_cap_and_reaches_github():
    from opswatch.reviewers import _combine

    ordinary = [
        {
            "verdict": "changes_requested",
            "security": CHECKS,
            "findings": [f"[High][Reliability] app.py:{i * 5 + j} — Lost write" for j in range(1, 6)],
        }
        for i in range(4)
    ]
    security = {
        "verdict": "changes_requested",
        "security": {**CHECKS, "privacy": "finding", "access": "finding"},
        "findings": [
            "[Low][Security] data.py:2 — Private field in log",
            "[Low][Security] data.py:8 — Missing access check",
        ],
    }
    result = _combine([*ordinary, security], 5, 5)
    assert len(result["findings"]) == 20
    assert result["findings"][-2:] == security["findings"]
    shared = {
        "coverage_limited": False,
        "review_progress": dict(batches=5, completed=5, files=2, omitted_files=0, masked_lines=0),
    }
    body = _body(
        HEAD,
        [
            dict(shared, role="bugs", verdict="pass", summary="Checked", findings=[]),
            dict(shared, role="quality", **result),
        ],
        base_sha="c" * 40,
    )
    assert body.count("⚠️ See findings") == 2
    assert "Private field in log" in body
    assert "Missing access check" in body


@pytest.mark.parametrize(
    "responses", [[OSError("private")], ["stable"], ["v1-nightly", RuntimeError("private")]]
)
async def test_nightly_offline_does_not_consume_review_slot(workspace, commands, monkeypatch, responses):
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    commands.metadata["isCrossRepository"] = False
    monkeypatch.setattr("opswatch.nightly_reviews.run", AsyncMock(side_effect=responses))
    monkeypatch.setattr(workspace[2], "_start", lambda *args: pytest.fail("slot claimed"))
    result = await run_review(workspace)
    assert "Nightly" in result["error"]
    assert "private" not in str(result)
    assert workspace[1].db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None


@pytest.mark.parametrize("fork", [True, None])
async def test_nightly_rejects_unverified_or_fork_pr(workspace, commands, monkeypatch, fork):
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    commands.metadata["isCrossRepository"] = fork
    result = await run_review(workspace)
    assert "same-repository" in result["error"]
    assert workspace[1].db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None


@pytest.mark.parametrize(
    "change",
    [
        {"author": {"login": "another-user"}},
        {"author": {"login": "owner", "is_bot": True}},
        {"author": None},
        {"commits": []},
        {"commits": [{"oid": HEAD, "authors": [{"login": "owner"}, {"login": "another-user"}]}]},
        {"commits": [{"oid": HEAD, "authors": [{}]}]},
        {"commits": [{"oid": "0" * 40, "authors": [{"login": "owner"}]}]},
        {"commits": [{"oid": HEAD, "authors": [{"login": "owner"}]}] * 100},
    ],
)
async def test_desktop_refuses_unknown_authorship_before_diff_or_reservation(
    workspace, commands, monkeypatch, change
):
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    commands.metadata.update(isCrossRepository=False, **change)
    desktop = AsyncMock()
    reader = AsyncMock(wraps=commands.run)
    monkeypatch.setattr("opswatch.nightly_reviews.run", desktop)
    monkeypatch.setattr("opswatch.reviews.run", reader)
    result = await run_review(workspace)
    assert "signed-in account" in result["error"]
    assert "another-user" not in str(result)
    assert workspace[1].db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None
    assert [call.args[0][:3] for call in reader.await_args_list] == [
        ["gh", "api", "user"],
        ["gh", "pr", "view"],
    ]
    assert "author,commits" in reader.await_args_list[1].args[0][-1]
    desktop.assert_not_awaited()


async def test_nightly_requires_verified_viewer_and_rechecks_after_diff(workspace, commands, monkeypatch):
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    commands.metadata["isCrossRepository"] = False
    calls = []

    async def changed(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "diff"]:
            commands.metadata["commits"][0]["authors"] = [{"login": "stranger"}]
        calls.append(argv[:3])
        return await commands.run(argv, **kwargs)

    desktop = AsyncMock()
    monkeypatch.setattr("opswatch.nightly_reviews.run", desktop)
    monkeypatch.setattr("opswatch.reviews.run", changed)
    commands.viewer["id"] = True
    assert "signed-in" in (await run_review(workspace))["error"]
    assert calls == [["gh", "api", "user"]]
    commands.viewer["id"] = 123
    assert "signed-in" in (await run_review(workspace))["error"]
    assert calls[-3:] == [["gh", "pr", "view"], ["gh", "pr", "diff"], ["gh", "pr", "view"]]
    assert not workspace[1].db.execute("SELECT 1 FROM pr_reviews WHERE started IS NOT NULL").fetchone()
    desktop.assert_not_awaited()


@pytest.mark.parametrize("when", ["before", "after", "during_preflight", "codex"])
async def test_strict_nightly_requires_signatures_before_review(
    workspace, commands, monkeypatch, signature_response, when
):
    config, store, jobs = workspace
    if when != "codex":
        monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    commands.metadata["isCrossRepository"] = False
    config.repair.require_signed_commits = when != "during_preflight"
    calls = []

    async def read(argv, **kwargs):
        calls.append(argv[:3])
        if argv[:3] == ["gh", "api", "graphql"]:
            response = signature_response(commands.metadata, 17)
            if when == "before" or ["gh", "pr", "diff"] in calls:
                response["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["signature"][
                    "isValid"
                ] = False
            return json.dumps(response)
        return await commands.run(argv, **kwargs)

    async def tighten(*args, **kwargs):
        config.repair.require_signed_commits = True

    desktop = AsyncMock()
    if when == "during_preflight":
        monkeypatch.setattr("opswatch.nightly_reviews.NightlyReviews.check_ready", tighten)
    monkeypatch.setattr("opswatch.nightly_reviews.run", desktop)
    monkeypatch.setattr("opswatch.reviews.run", read)
    job = await run_review(workspace)
    if when == "codex":
        assert job["status"] == "passed"
        assert ["gh", "api", "graphql"] not in calls
    else:
        assert job["status"] == "blocked"
        assert "signature" in job["error"].lower()
        assert (["gh", "pr", "diff"] in calls) is (when != "before")
        assert store.db.execute("SELECT started FROM pr_reviews").fetchone()[0] is None
    desktop.assert_not_awaited()


@pytest.mark.parametrize("author_changed", [False, True])
async def test_nightly_large_review_isolates_each_batch(
    workspace, commands, monkeypatch, author_changed, signature_response
):
    from opswatch.dashboard import snapshot

    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    large_pr(commands)
    commands.metadata["isCrossRepository"] = False
    workspace[0].repair.require_signed_commits = True
    signatures = []

    async def read(argv, **kwargs):
        if argv[:3] == ["gh", "api", "graphql"]:
            signatures.append(argv)
            return json.dumps(signature_response(commands.metadata, 17))
        return await commands.run(argv, **kwargs)

    monkeypatch.setattr("opswatch.reviews.run", read)
    prompts, reports = [], {}
    origin = "https://app.t3.codes/threads/11111111-1111-1111-1111-111111111111/"

    async def desktop(argv, *, stdin, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "list":
            return "[]"
        if argv[2] == "show":
            return json.dumps(
                {
                    "thread": dict(
                        threadId=argv[3],
                        link=origin + argv[3],
                        projectId="project",
                        status="completed",
                        providerInstanceId="codex",
                        runtimeMode="full-access",
                        model=workspace[0].agent.model,
                        latestRunId="run-" + argv[3],
                    ),
                    "messages": [{"role": "assistant", "runId": "run-" + argv[3], "text": reports[argv[3]]}],
                }
            )
        assert argv[2] == "start"
        prompts.append(stdin)
        if author_changed:
            commands.metadata["author"] = {"login": "collaborator"}
        output = dict(verdict="pass", findings=[], summary="OK")
        if "Quality" in argv[argv.index("--title") + 1]:
            output["security"] = CHECKS
        identity = f"22222222-2222-2222-2222-{len(prompts):012d}"
        reports[identity] = json.dumps(output)
        return json.dumps(dict(status="completed", threadId=identity, runId="run-" + identity))

    monkeypatch.setattr("opswatch.nightly_reviews.run", desktop)
    result = await run_review(workspace)
    if author_changed:
        assert result["status"] == "blocked"
        assert "signed-in" in result["error"]
        assert len(prompts) == 2
        return
    assert result["status"] == "passed", result
    assert len(signatures) == 5  # Before and after diff, between batches, at completion.
    assert len(prompts) == 6
    assert all(p.count("run_part_") == 1 for p in prompts)
    assert "nightly_thread_history" not in result
    job = snapshot(workspace[0], include_nightly=True)["pr_reviews"][0]
    calls = job["nightly_thread_history"]
    metrics = json.loads(workspace[1].db.execute("SELECT metrics FROM pr_reviews").fetchone()[0])
    assert metrics["nightly_calls"] == 6
    assert metrics["model"] == workspace[0].agent.model
    group = outcomes(workspace[0])["current"]["reviews"]["by_model"][metrics["model"]]
    assert group["nightly_calls"] == group["calls"] == 6
    assert group["timed_calls"] == 6
    assert group["total_call_ms"] >= group["slowest_call_ms"] >= 0
    assert group["usage_calls"] == 0
    assert "usage_calls" not in metrics
    assert set(calls) == {"bugs", "quality"}
    assert all([item["call"] for item in role] == [1, 2, 3] for role in calls.values())
    assert len({item["path"] for role in calls.values() for item in role}) == 6


async def test_nightly_timeout_warns_about_desktop(workspace, commands, monkeypatch):
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    commands.metadata["isCrossRepository"] = False

    async def stalled(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "list":
            return "[]"
        await asyncio.Event().wait()

    monkeypatch.setattr("opswatch.nightly_reviews.run", stalled)
    monkeypatch.setattr(workspace[2], "_review_config", lambda: workspace[0])
    workspace[0].repair.timeout_seconds = 0.01
    async with asyncio.timeout(3):
        result = await run_review(workspace)
    assert result["status"] == "blocked"
    assert "desktop turn may still be running" in str(result["reviews"])


async def test_busy_mapped_scan_saves_queue_and_receipt_once(workspace, transient_writer, monkeypatch):
    _, store, jobs = workspace
    jobs.configure_automatic("on")
    observed_ns = time.time_ns()
    pulls = AsyncMock(return_value=[(time.time() + 1, 17, observed_ns)])
    monkeypatch.setattr("opswatch.auto_reviews.open_pulls", pulls)
    transient_writer(store)
    assert await asyncio.wait_for(scan(jobs), 4) == {("owner/web", 17): observed_ns}
    pulls.assert_awaited_once()
    assert store.get("auto_review_scan")["queued"] == 1
    assert jobs.claim()["number"] == 17


async def test_queue_and_partial_codex_usage_stay_local(workspace, commands, monkeypatch):
    from opswatch.cloud_bridge import relay_snapshot
    from opswatch.dashboard import snapshot
    from opswatch.health import health_report

    config, store, jobs = workspace
    jobs.enqueue("web", 17)
    with store.db as db:
        db.execute("UPDATE pr_reviews SET created=created-7200")

    async def runner(argv, **kwargs):
        result = await commands.run(argv, **kwargs)
        if argv[0] != "codex":
            return result
        assert "--json" in argv
        assert "--output-last-message" in argv
        if len(commands.prompts) == 2:
            return "unavailable"
        return (
            '{"type":"item.completed","item":{"text":"private-marker"}}\n'
            '{"type":"turn.completed","usage":{"input_tokens":500,"cached_input_tokens":234,'
            '"output_tokens":100,"extra":"private-marker"}}\n'
        )

    monkeypatch.setattr("opswatch.reviews.run", runner)
    job = jobs.claim()
    await jobs.execute(job)
    local = snapshot(config, include_feedback=True)["pr_reviews"][0]
    assert local["status"] == "passed"
    measurements = local["local_metrics"]
    assert measurements["queue_wait_ms"] == round(1000 * (job["updated"] - job["created"]))
    assert measurements["elapsed_ms"] < 7200000 <= measurements["queue_wait_ms"]
    assert "to_findings_ms" not in measurements
    assert measurements["calls"] == 2
    assert measurements["model"] == config.agent.model
    assert "stop_reason" not in measurements
    group = outcomes(config)["current"]["reviews"]["by_model"][measurements["model"]]
    assert group["usage_calls"] == 1
    assert measurements["timed_calls"] == group["timed_calls"] == 2
    assert group["slowest_call_ms"] <= measurements["elapsed_ms"]
    assert group["input_tokens"] == 500
    assert group["cached_input_tokens"] == 234
    assert group["output_tokens"] == 100
    assert measurements["usage_calls"] == 1
    assert measurements["input_tokens"] == 500
    assert measurements["cached_input_tokens"] == 234
    assert measurements["output_tokens"] == 100
    for result in (health_report(config)["review_metrics"], outcomes(config)["current"]["reviews"]):
        assert result["usage_calls"] == 1
        assert result["input_tokens"] == 500
        assert result["timed_queue"] == 1
    assert "private-marker" not in store.db.execute("SELECT metrics FROM pr_reviews").fetchone()[0]
    for public in (snapshot(config), relay_snapshot(config)):
        assert "local_metrics" not in json.dumps(public)
        assert "input_tokens" not in json.dumps(public)
        assert "total_call_ms" not in json.dumps(public)


async def test_health_aggregates_only_numeric_local_metrics(workspace, commands):
    from opswatch.health import health_report

    config, store, _ = workspace
    large_pr(commands)
    result = await run_automatic_review(workspace, commands)
    assert result["status"] == "passed"
    metrics = health_report(config)["review_metrics"]
    assert metrics["reviews"] == 1
    assert metrics["batches"] == 3
    assert metrics["calls"] == 6
    assert metrics["elapsed_ms"] >= 0
    assert all(type(v) is int for v in metrics.values())
    public = _body(HEAD, result["reviews"], base_sha=commands.metadata["baseRefOid"])
    assert "elapsed_ms" not in public
    assert "metrics" not in public
    with store.db as db:
        db.execute("UPDATE pr_reviews SET metrics='private-marker'")
    assert "review_metrics" not in health_report(config)


async def test_review_reloads_metadata_after_stale_closure(workspace, commands, monkeypatch):
    _, _, jobs = workspace
    stale = True

    async def delayed(argv, **kwargs):
        nonlocal stale
        if stale and argv[:3] == ["gh", "pr", "view"]:
            stale = False
            jobs.record_state("owner/web", 17, "OPEN", time.time_ns())
            return json.dumps({"url": PR_URL, "state": "CLOSED"})
        return await commands.run(argv, **kwargs)

    monkeypatch.setattr("opswatch.reviews.run", delayed)
    result = await run_review(workspace)
    assert result["status"] == "passed", result
    assert not stale


async def test_repeated_conflicting_closures_stop_after_one_retry(workspace, commands, monkeypatch):
    _, _, jobs = workspace
    calls = []

    async def conflicting(argv, **kwargs):
        calls.append(argv)
        jobs.record_state("owner/web", 17, "OPEN", time.time_ns())
        return json.dumps({"url": PR_URL, "state": "CLOSED"})

    monkeypatch.setattr("opswatch.reviews.run", conflicting)
    result = await run_review(workspace)
    assert result["status"] == "blocked"
    assert len(calls) == 2
    assert not commands.prompts
