"""Exercise the durable PR queue and its local reviewer boundary without network access."""

import asyncio
import json
from contextlib import closing
from pathlib import Path

import pytest

from opswatch.config import Config
from opswatch.repairs import Repairs
from opswatch.reviews import PullRequests, review_snapshot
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
        }
        self.diff = DIFF
        self.prompts = []
        self.results = [{"verdict": "pass", "summary": "No findings", "findings": []} for _ in range(2)]
        self.after_review = {}

    async def run(self, argv, **kwargs):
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
