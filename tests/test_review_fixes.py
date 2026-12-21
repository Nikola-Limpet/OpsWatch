"""PR fixes against real Git remotes. GitHub, reviews and the coding agent are scripted."""

import asyncio
import json
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from opswatch import repairs
from opswatch.account_reviews import ACCOUNT, AUTO_SINCE
from opswatch.config import Config
from opswatch.dashboard import application, snapshot
from opswatch.process import run as real_run
from opswatch.review_fixes import FIX_CONFLICT, FIX_LIMIT, ReviewFixes, ReviewFixWorker
from opswatch.reviews import PullRequests
from opswatch.storage import Store

FINDING = "[High][Reliability] app.py:1 — Wrong value. Fix: use 3. Verify: add a test."
pytestmark = pytest.mark.usefixtures("codex_login")
IDENTITY = {
    f"GIT_{role}_{field}": value
    for role in ("AUTHOR", "COMMITTER")
    for field, value in (("NAME", "Private"), ("EMAIL", "private@school.example"))
}


class Flow:
    def __init__(self, tmp_path, monkeypatch, *, mapped=True):
        self.source, self.remote = tmp_path / "source", tmp_path / "remote.git"
        self.source.mkdir()
        (self.source / "app.py").write_text("value = 1\n")
        for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "baseline"]):
            self.git(*args)
        self.git("switch", "-c", "feature/value")
        self.head = self.commit("value = 2\n")
        self.git("clone", "--bare", str(self.source), str(self.remote))
        repositories = [{"id": "web", "github": "owner/web", "checks": [["true"]]}] if mapped else []
        self.config = Config.model_validate(
            {
                "data_dir": str(tmp_path / "data"),
                "repair": {"enabled": True, "max_per_day": 2, "repositories": repositories},
                "targets": [
                    {
                        "id": "web",
                        "name": "Web",
                        "kind": "http",
                        "url": "https://example.com",
                        **({"repair_repo": "web"} if mapped else {}),
                    }
                ],
            }
        )
        self.store = Store(self.config.data_dir)
        self.worker = ReviewFixWorker(self.config, self.store)
        self.jobs = self.worker.jobs
        self.pull = {
            "url": "https://github.com/owner/web/pull/10",
            "state": "OPEN",
            "isDraft": False,
            "isCrossRepository": False,
            "headRefName": "feature/value",
            "headRefOid": self.head,
            "baseRefName": "main",
            "author": {"login": "octo"},
            "commits": [{"oid": self.head, "authors": [{"login": "Octo"}]}],
        }
        self.default = "main"
        self.calls, self.prompts, self.reviewed, self.edits, self.verdicts = [], [], [], [], []
        self.before_push = None
        self.review_id = self.save_review("web")
        monkeypatch.setattr(repairs, "run", self.run)
        monkeypatch.setattr(repairs, "review_patch", self.review)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.source,
            check=True,
            capture_output=True,
            text=True,
            env={**repairs.repair_environment(), **IDENTITY},
        ).stdout.strip()

    def commit(self, text):
        (self.source / "app.py").write_text(text)
        self.git("commit", "-am", "change")
        return self.git("rev-parse", "HEAD")

    def tip(self):
        return self.git("rev-parse", "refs/heads/feature/value", cwd=self.remote)

    def save_review(self, repository, number=10, status="changes_requested"):
        reviews = [
            {
                "role": role,
                "round": 1,
                "verdict": "changes_requested",
                "summary": "Done",
                "findings": [FINDING],
            }
            for role in ("bugs", "quality")
        ]
        with self.store.db as db:
            cursor = db.execute(
                "INSERT INTO pr_reviews"
                "(repository,github,base,number,status,created,updated,head_sha,reviews)"
                " VALUES (?,'owner/web','main',?,?,1,1,?,?)",
                (repository, number, status, self.head, json.dumps(reviews)),
            )
        return f"PR-{cursor.lastrowid:04d}"

    async def run(self, argv, **options):
        argv = [str(self.remote) if part == "https://github.com/owner/web.git" else part for part in argv]
        self.calls.append(argv)
        if argv[:3] == ["gh", "repo", "view"]:
            return json.dumps(
                {
                    "nameWithOwner": "owner/web",
                    "viewerPermission": "WRITE",
                    "defaultBranchRef": {"name": self.default},
                }
            )
        if argv[:3] == ["gh", "pr", "view"]:
            return json.dumps(self.pull)
        if argv == ["gh", "api", "user"]:
            return json.dumps({"login": "octo", "id": 42, "email": "private@school.example"})
        if argv[0] == "codex":
            self.prompts.append(options["stdin"])
            edit, result = self.edits.pop(0)
            if callable(edit):
                await edit(Path(options["cwd"]))
            elif edit is not None:
                (Path(options["cwd"]) / "app.py").write_text(edit)
            output = Path(argv[argv.index("--output-last-message") + 1])
            response = {"id": "F1", "action": "fixed", "evidence": "Set to 3."}
            output.write_text(
                json.dumps({"outcome": "fixed", "summary": "Corrected", "responses": [response], **result})
            )
            return ""
        if "push" in argv and self.before_push:
            self.before_push()
        return await real_run(argv, **options)

    async def review(self, config, model, patch, context, *, runner, round_number):
        self.reviewed.append((patch, context))
        verdict = self.verdicts.pop(0) if self.verdicts else "pass"
        return [
            {
                "role": role,
                "round": round_number,
                "verdict": verdict,
                "summary": "Done",
                "findings": [FINDING] if verdict == "changes_requested" else [],
            }
            for role in ("bugs", "quality")
        ]

    async def execute(self):
        job = self.jobs.enqueue(self.review_id, "owner")
        await self.worker.execute(self.jobs.claim())
        return self.jobs.get(job["id"])

    def pushed(self):
        return [call for call in self.calls if "push" in call]


@pytest.fixture
def flow(tmp_path, monkeypatch):
    value = Flow(tmp_path, monkeypatch)
    yield value
    value.store.close()


@pytest.mark.parametrize("failure", ["checkout", "publication", None])
async def test_signature_policy_blocks_unverified_branch_before_code_or_push(
    flow, monkeypatch, signature_response, failure
):
    flow.config.repair.require_signed_commits = True
    flow.pull["baseRefOid"] = flow.git("rev-parse", "main")
    flow.edits = [("value = 3\n", {})]
    verified = []

    async def read(argv, **kwargs):
        if argv[:3] == ["gh", "api", "graphql"]:
            response = signature_response(flow.pull, 10, "octo", 42)
            stage = "publication" if verified else "checkout"
            verified.append(stage)
            if failure == stage:
                response["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
                    "signature"
                ] = None
            return json.dumps(response)
        return await flow.run(argv, **kwargs)

    monkeypatch.setattr(repairs, "run", read)
    result = await flow.execute()
    if failure:
        assert result["status"] == "blocked"
        assert "signature" in result["error"]
        assert flow.tip() == flow.head
        assert not flow.pushed()
        assert bool(flow.prompts) is (failure == "publication")
    else:
        assert result["status"] == "pushed"
        assert len(flow.pushed()) == 1
    if failure == "checkout":
        assert not any("clone" in call for call in flow.calls)
    else:
        assert verified == ["checkout", "publication"]


@pytest.mark.parametrize("nightly", [False, True])
async def test_strict_follow_up_skips_only_the_unsigned_fix_on_nightly(
    flow, monkeypatch, signature_response, nightly
):
    if nightly:
        monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "fixture")
    flow.config.repair.require_signed_commits = True
    flow.pull["baseRefOid"] = flow.git("rev-parse", "main")
    flow.edits = [("value = 3\n", {})]

    async def read(argv, **kwargs):
        if argv[:3] == ["gh", "api", "graphql"]:
            return json.dumps(signature_response(flow.pull, 10, "octo", 42))
        return await flow.run(argv, **kwargs)

    monkeypatch.setattr(repairs, "run", read)
    result = await flow.execute()
    assert result["status"] == "pushed"
    assert result["commit_sha"] == flow.tip()
    queued = flow.store.db.execute("SELECT count(*) FROM pr_reviews WHERE status='queued'").fetchone()[0]
    if not nightly:
        assert queued == 1
        assert "queued" in result["review_note"]
        return
    assert queued == 0
    assert "unsigned" in result["review_note"]
    assert "read-only Codex" in result["review_note"]
    requests = flow.jobs.requests
    head = flow.tip()
    assert requests.recorded("OWNER/Web", 10, head)
    assert not requests.recorded("other/web", 10, head)
    assert not requests.recorded("owner/web", 11, head)
    assert not requests.recorded("owner/web", 10, "f" * 40)
    flow.config.repair.require_signed_commits = False
    assert not requests.recorded("owner/web", 10, head)
    flow.config.repair.require_signed_commits = True
    flow.store.set(AUTO_SINCE, 123)
    assert requests.enqueue("web", 10, auto_since=123, expected_head=head) is None
    monkeypatch.delenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT")
    assert requests.enqueue("web", 10, auto_since=123, expected_head=head)["status"] == "queued"


async def test_tightened_signature_policy_stops_before_setup_or_coding(flow, monkeypatch):
    async def read(argv, **kwargs):
        result = await flow.run(argv, **kwargs)
        if "clone" in argv:
            flow.config.repair.require_signed_commits = True
        return result

    monkeypatch.setattr(repairs, "run", read)
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "Signature policy changed" in result["error"]
    assert not flow.prompts
    assert not flow.pushed()
    assert not any("worktree" in call for call in flow.calls)


async def test_fix_pushes_one_reviewed_commit_to_the_pr_branch_and_requests_a_new_review(flow):
    flow.edits = [("value = 3\n", {})]
    result = await flow.execute()
    assert result["status"] == "pushed", result
    tip = flow.tip()
    assert tip == result["commit_sha"] != flow.head
    assert flow.git("rev-list", f"{flow.head}..{tip}", cwd=flow.remote) == tip
    assert flow.git("show", f"{tip}:app.py", cwd=flow.remote) == "value = 3"
    assert flow.git("rev-parse", "main", cwd=flow.remote) == flow.git("rev-parse", "main")
    author = flow.git("show", "-s", "--format=%an <%ae> %cn <%ce>%n%B", tip, cwd=flow.remote)
    assert author.count("octo <42+octo@users.noreply.github.com>") == 2
    assert "private" not in author.lower()
    assert "address review findings on #10" in author
    # The first pass receives the saved findings. The fresh reviewers do not.
    assert "Wrong value" in flow.prompts[0] and "1 fixed" in result["summary"]
    assert "Wrong value" not in json.dumps(flow.reviewed)
    assert "-value = 2" in flow.reviewed[0][0] and "value = 1" not in flow.reviewed[0][0]
    queued = flow.store.db.execute("SELECT * FROM pr_reviews WHERE status='queued'").fetchall()
    assert len(queued) == 1 and f"PR-{queued[0]['id']:04d}" in result["review_note"]
    # The queued review replaces this one, so the button moves to the newest result.
    with pytest.raises(ValueError, match="out of date"):
        flow.jobs.enqueue(flow.review_id, "owner")


async def test_account_coverage_reviews_the_new_commit_without_a_second_request(tmp_path, monkeypatch):
    flow = Flow(tmp_path, monkeypatch, mapped=False)
    flow.store.set(ACCOUNT, {"account": "owner", "post_comments": True, "repositories": ["owner/web"]})
    flow.store.set(AUTO_SINCE, 1)
    flow.edits = [("value = 3\n", {})]
    visible = snapshot(flow.config)["pr_reviews"][0]
    # The account scope alone has no local commands, and the dashboard says so.
    assert visible["fix"] == {"available": True, "checks": 0, "job": None}
    result = await flow.execute()
    assert result["status"] == "pushed", result
    assert "automatic review" in result["review_note"]
    with pytest.raises(ValueError, match="already has a pushed fix"):
        flow.jobs.enqueue(flow.review_id, "owner")
    assert not flow.store.db.execute("SELECT 1 FROM pr_reviews WHERE status='queued'").fetchone()
    flow.store.close()


async def test_failed_check_stops_the_push_after_one_correction(flow):
    flow.config.repair.repositories[0].checks = [
        ["python3", "-B", "-c", "from app import value; assert value == 3, value"]
    ]
    flow.edits = [("value = 4\n", {}), ("value = 5\n", {})]
    result = await flow.execute()
    assert result["status"] == "blocked" and result["failed_check"] == "Check 1 of 1 (python3)"
    assert len(flow.prompts) == 2 and "Wrong value" in flow.prompts[1]
    assert not flow.pushed() and flow.tip() == flow.head


async def test_reviewers_can_stop_the_push(flow):
    flow.edits, flow.verdicts = [("value = 4\n", {}), ("value = 5\n", {})], ["changes_requested"] * 2
    result = await flow.execute()
    assert result["status"] == "blocked" and "Nothing was pushed." in result["error"]
    assert not flow.pushed()


async def test_disputed_findings_leave_the_pr_unchanged(flow):
    dispute = {"id": "F1", "action": "disputed", "evidence": "The value is read from settings."}
    flow.edits = [(None, {"responses": [dispute]})]
    result = await flow.execute()
    assert result["status"] == "blocked" and "no file changes" in result["error"]
    assert "read from settings" in result["summary"]
    assert flow.tip() == flow.head


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"state": "MERGED"}, "no longer open"),
        ({"isCrossRepository": True}, "fork"),
        ({"headRefOid": "b" * 40}, "newer commits"),
        ({"baseRefName": "release"}, "another branch"),
        ({"url": "https://github.com/other/web/pull/10"}, "verify the pull request"),
        ({"headRefName": "main", "baseRefName": "main"}, "pull request branch"),
        ({"author": {"login": "mallory"}}, "signed-in account"),
        ({"author": "octo"}, "signed-in account"),
        ({"commits": None}, "signed-in account"),
        ({"commits": [{"oid": "0" * 40, "authors": [{"login": "octo"}]}]}, "signed-in account"),
        ({"commits": [{"authors": [{"login": "octo"}, {"login": "mallory"}]}]}, "signed-in account"),
        ({"commits": [{"authors": [{"login": ""}]}]}, "signed-in account"),
        ({"commits": []}, "signed-in account"),
        ({"commits": [{"authors": [{"login": "octo"}]}] * 100}, "signed-in account"),
    ],
)
async def test_unverified_pull_requests_never_reach_the_agent(flow, change, message):
    flow.pull.update(change)
    result = await flow.execute()
    assert result["status"] == "blocked" and message in result["error"]
    assert not flow.prompts and not flow.pushed()
    if change.get("state") == "MERGED":
        review = snapshot(flow.config)["pr_reviews"][0]
        assert review["pr_state"] == "merged"
        assert not review["fix"]["available"]
        with pytest.raises(ValueError, match="out of date"):
            flow.jobs.enqueue(flow.review_id, "user")
        return
    # No agent ran, so the request does not use one of the two daily fixes.
    for _ in range(2):
        assert (await flow.execute())["status"] == "blocked"


@pytest.mark.parametrize(
    "extra",
    [None, {}, {"authors": []}, {"authors": [{"login": "octo"}, None]}, {"authors": "octo"}],
)
async def test_unverified_commit_cannot_hide_among_verified_commits(flow, extra):
    flow.pull["commits"].insert(0, {"oid": "0" * 40, **extra} if extra is not None else None)
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "signed-in account" in result["error"]
    assert not flow.prompts
    assert not flow.pushed()


async def test_a_main_branch_never_receives_an_agent_commit(flow):
    flow.default = "feature/value"
    result = await flow.execute()
    assert result["status"] == "blocked" and "main branch" in result["error"]
    assert not flow.prompts


@pytest.mark.parametrize("rewound", [False, True])
async def test_a_branch_that_moves_before_the_push_is_never_overwritten(flow, rewound):
    newer = flow.git("rev-parse", "main") if rewound else flow.commit("value = 9\n")

    def move():
        flow.git("push", "--force", str(flow.remote), f"{newer}:refs/heads/feature/value")

    flow.edits, flow.before_push = [("value = 3\n", {})], move
    result = await flow.execute()
    assert result["status"] == "blocked" and "did not accept the push" in result["error"]
    assert flow.tip() == newer
    assert "commit_url" not in snapshot(flow.config)["pr_reviews"][0]["fix"]["job"]


async def test_a_lost_push_response_is_confirmed_from_the_branch(flow, monkeypatch):
    original = flow.run

    async def lost(argv, **options):
        result = await original(argv, **options)
        if "push" in argv:
            raise RuntimeError("git exited 128: connection reset")
        return result

    monkeypatch.setattr(repairs, "run", lost)
    flow.edits = [("value = 3\n", {})]
    result = await flow.execute()
    assert result["status"] == "pushed" and flow.tip() == result["commit_sha"]


async def test_workflow_and_secret_files_cannot_be_pushed(flow):
    async def edit(tree):
        (tree / ".github/workflows").mkdir(parents=True)
        (tree / ".github/workflows/ci.yml").write_text("on: push\n")

    flow.edits = [(edit, {})]
    result = await flow.execute()
    assert result["status"] == "blocked" and "GitHub Actions" in result["error"]
    assert flow.tip() == flow.head


async def test_cancellation_and_withdrawn_access_stop_before_publication(flow):
    async def cancel(tree):
        flow.jobs.cancel("FX-0001")

    async def withdraw(tree):
        flow.config.targets[0].enabled = False

    flow.edits = [(cancel, {}), (withdraw, {})]
    assert (await flow.execute())["status"] == "cancelled"
    result = await flow.execute()
    assert result["status"] == "cancelled" and "review scope" in result["summary"]
    assert not flow.pushed()


def test_queue_is_idempotent_limited_and_only_accepts_current_findings(flow):
    first = flow.jobs.enqueue(flow.review_id, "owner")
    assert flow.jobs.enqueue(flow.review_id, "owner")["id"] == first["id"]
    newer = flow.save_review("web")
    with pytest.raises(ValueError, match=FIX_CONFLICT):
        flow.jobs.enqueue(newer, "owner")
    flow.jobs.cancel(first["id"])
    with pytest.raises(ValueError, match="out of date"):
        flow.jobs.enqueue(flow.review_id, "owner")
    with pytest.raises(ValueError, match="requested changes"):
        flow.jobs.enqueue(flow.save_review("web", 11, "passed"), "owner")
    for ref in ("PR-9999", "OW-0001", "PR-1; rm", None):
        with pytest.raises(ValueError, match="Review not found"):
            flow.jobs.enqueue(ref, "owner")
    for number in (12, 13):
        flow.jobs.enqueue(flow.save_review("web", number), "owner")
    with pytest.raises(ValueError, match=FIX_LIMIT):
        flow.jobs.enqueue(flow.save_review("web", 14), "owner")


def test_superseded_queued_fix_cancels_before_claim_without_spending_a_slot(flow):
    job = flow.jobs.enqueue(flow.review_id, "owner")
    flow.save_review("web", status="passed")
    assert flow.jobs.claim() is None
    saved = flow.jobs.get(job["id"])
    assert saved["status"] == "cancelled"
    assert "out of date" in saved["summary"]
    assert not flow.prompts
    assert not flow.pushed()


async def test_newer_verdict_while_coding_prevents_a_stale_push(flow):
    async def replace(tree):
        (tree / "app.py").write_text("value = 3\n")
        flow.save_review("web", status="passed")

    flow.edits = [(replace, {})]
    result = await flow.execute()
    assert result["status"] == "cancelled"
    assert "out of date" in result["summary"]
    assert len(flow.prompts) == 1
    assert not flow.pushed()
    assert flow.tip() == flow.head


def test_unrelated_history_does_not_invalidate_an_active_fix(flow):
    queued = flow.jobs.enqueue(flow.review_id, "owner")
    for i in range(40):
        flow.save_review("web", number=100 + i)
    assert flow.jobs.claim()["id"] == queued["id"]


async def test_repair_worker_runs_queued_review_fixes(flow):
    flow.edits = [("value = 3\n", {})]
    flow.jobs.enqueue(flow.review_id, "owner")
    service = asyncio.create_task(repairs.RepairWorker(flow.config, flow.store).serve())
    try:
        async with asyncio.timeout(20):
            while flow.jobs.get("FX-0001")["status"] != "pushed":
                await asyncio.sleep(0.05)
    finally:
        service.cancel()
        await asyncio.gather(service, return_exceptions=True)
    assert flow.tip() != flow.head


async def test_dashboard_starts_a_fix_without_accepting_code_or_targets(flow):
    app = application(flow.config)
    url = f"/api/reviews/{flow.review_id}/fix"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        token = (await client.get("/api/csrf")).json()
        headers = {"Origin": "http://localhost", "X-OpsWatch-CSRF": next(iter(token.values()))}
        assert (await client.post(url, json={})).status_code == 403
        assert (await client.post(url, headers=headers, json={"branch": "main"})).status_code == 400
        assert (await client.post("/api/reviews/OW-1/fix", headers=headers, json={})).status_code == 404
        response = await client.post(url, headers=headers, json={})
        assert response.status_code == 202 and response.json()["status"] == "queued"
        data = (await client.get("/api/snapshot")).json()["pr_reviews"][0]["fix"]
        assert data["available"] is False and data["job"]["id"] == "FX-0001"
        assert data["checks"] == 1
        assert str(flow.config.data_dir) not in json.dumps(data)


async def test_cloud_fix_round_trip_names_only_a_fixable_review(flow):
    from test_cloud_store import MemoryRelay

    from opswatch.cloud_bridge import CloudBridge
    from opswatch.cloud_relay import application as relay_application

    relay = MemoryRelay()
    app = relay_application(relay, "bridge-secret-test", "csrf-secret")
    identity = str(uuid4())
    headers = {
        "Origin": "http://localhost",
        "X-OpsWatch-CSRF": "csrf-secret",
        "X-OpsWatch-Request-ID": identity,
    }
    other = flow.save_review("web", 11, "passed")
    url = f"/api/reviews/{flow.review_id}/fix"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        bridge = CloudBridge(
            flow.config,
            flow.store,
            client=client,
            clock=relay.clock,
            url="http://localhost",
            token="bridge-secret-test",
            anonymous_transport=httpx.MockTransport(lambda _: httpx.Response(403)),
            publish_icons=False,
        )
        assert await bridge.sync_once()
        assert (await client.post(url, json={})).status_code == 403
        assert (await client.post(url, headers=headers, json={"head": "x"})).status_code == 400
        assert (await client.post(f"/api/reviews/{other}/fix", headers=headers, json={})).status_code == 409
        assert (await client.post(url, headers=headers, json={})).status_code == 202
        assert await bridge.sync_once()
        receipt = (await client.get(f"/api/commands/{identity}")).json()
        assert receipt["state"] == "done", receipt
        assert receipt["result"]["id"] == "FX-0001"
        review = next(
            r for r in (await client.get("/api/snapshot")).json()["pr_reviews"] if r["id"] == flow.review_id
        )
        assert review["fix"]["job"]["status"] == "queued"


def test_interrupted_fix_is_recorded_and_can_be_requested_again(flow):
    flow.jobs.enqueue(flow.review_id, "owner")
    flow.jobs.claim()
    ReviewFixes(flow.config, flow.store).recover_interrupted()
    assert flow.jobs.get("FX-0001")["status"] == "interrupted"
    assert flow.jobs.enqueue(flow.review_id, "owner")["id"] == "FX-0002"
    assert PullRequests(flow.config, flow.store).claim() is None
    assert time.time() - flow.jobs.get("FX-0002")["created"] < 60


async def test_transient_lock_on_push_receipt_keeps_one_commit_and_one_followup(flow, transient_writer):
    flow.edits = [("value = 3\n", {})]
    flow.before_push = lambda: transient_writer(flow.store)
    result = await flow.execute()
    assert result["status"] == "pushed", result
    assert len(flow.pushed()) == len(flow.prompts) == len(flow.reviewed) == 1
    assert flow.store.db.execute("SELECT count(*) FROM pr_reviews WHERE status='queued'").fetchone()[0] == 1


async def test_refresh_states_verifies_github_and_keeps_review_history(flow, monkeypatch):
    requests = flow.jobs.requests
    flow.save_review("web")
    flow.store.set(AUTO_SINCE, 123)
    with flow.store.db as db:
        db.execute("UPDATE pr_reviews SET comment_status='failed'")
    assert snapshot(flow.config)["review_failed_deliveries"] == 2
    calls = []

    async def view(args, **kwargs):
        calls.append(args)
        return json.dumps(flow.pull)

    monkeypatch.setattr("opswatch.reviews.run", view)
    flow.pull.update(state="MERGED", url="https://github.com/other/web/pull/10")
    await requests.refresh_states({}, 123)
    assert snapshot(flow.config)["pr_reviews"][0]["pr_state"] is None
    flow.pull.update(state="CLOSED", url="https://github.com/owner/web/pull/10")
    await requests.refresh_states({}, 123)
    reviews = snapshot(flow.config)["pr_reviews"]
    assert len(reviews) == 2
    assert snapshot(flow.config)["review_failed_deliveries"] == 0
    assert all(r["pr_state"] == "closed" and not r["fix"]["available"] for r in reviews)
    assert all(r["status"] == "changes_requested" and r["reviews"] for r in reviews)
    await requests.refresh_states({("owner/web", 10): time.time_ns()}, 123)
    assert snapshot(flow.config)["pr_reviews"][0]["open_observed_at"]
    assert snapshot(flow.config)["pr_reviews"][0]["fix"]["available"]
    flow.pull["state"] = "MERGED"
    await requests.refresh_states({}, 123)
    await requests.refresh_states({}, 123)
    assert all(r["pr_state"] == "merged" for r in snapshot(flow.config)["pr_reviews"])
    assert len(calls) == 3


async def test_old_inventory_cannot_reopen_a_newly_closed_pr(flow):
    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    requests.record_state("owner/web", 10, "CLOSED", 20)
    await requests.refresh_states({("owner/web", 10): 10}, 123)
    review = snapshot(flow.config)["pr_reviews"][0]
    assert review["pr_state"] == "closed"
    assert not review["fix"]["available"]


async def test_restarted_scan_discards_inflight_lookup(flow, monkeypatch):
    flow.store.set(AUTO_SINCE, 123)

    async def view(*args, **kwargs):
        flow.store.set(AUTO_SINCE, 456)
        return json.dumps({**flow.pull, "state": "CLOSED"})

    monkeypatch.setattr("opswatch.reviews.run", view)
    await flow.jobs.requests.refresh_states({}, 123)
    assert snapshot(flow.config)["pr_reviews"][0]["pr_state"] is None


async def test_disabled_target_discards_inflight_merge(flow, monkeypatch):
    flow.store.set(AUTO_SINCE, 123)

    async def view(*args, **kwargs):
        flow.config.targets[0].enabled = False
        return json.dumps({**flow.pull, "state": "MERGED"})

    monkeypatch.setattr("opswatch.reviews.run", view)
    await flow.jobs.requests.refresh_states({}, 123)
    assert not flow.config.targets[0].enabled
    assert flow.store.get(AUTO_SINCE) == 123
    row = flow.store.db.execute("SELECT pr_state,pr_observed_ns FROM pr_reviews").fetchone()
    assert tuple(row) == (None, None)


async def test_inventory_rechecks_account_mapping_before_reopening(flow):
    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    flow.store.set(ACCOUNT, {"account": "owner", "repositories": ["owner/web"]})
    requests.record_state("owner/web", 10, "CLOSED", 10)
    keys = {("owner/web", 10): 20}
    matches, _ = await requests._refresh_targets(keys)
    assert matches
    flow.store.set(ACCOUNT, {"account": "owner", "repositories": ["owner/other"]})
    await requests._apply_inventory(matches, keys, 123)
    row = flow.store.db.execute("SELECT pr_state,pr_observed_ns FROM pr_reviews").fetchone()
    assert tuple(row) == ("closed", 10)


async def test_failed_lookup_is_counted_without_exposing_output(flow, monkeypatch, caplog):
    flow.store.set(AUTO_SINCE, 123)
    flow.save_review("web", 11)

    async def view(args, **kwargs):
        if args[3] == "11":
            raise RuntimeError("private response")
        return json.dumps({**flow.pull, "state": "MERGED"})

    monkeypatch.setattr("opswatch.reviews.run", view)
    await flow.jobs.requests.refresh_states({}, 123)
    states = {r["number"]: r["pr_state"] for r in snapshot(flow.config)["pr_reviews"]}
    assert states == {11: None, 10: "merged"}
    assert "Could not refresh PR state for 1" in caplog.text
    assert "private response" not in caplog.text


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
async def test_direct_lookup_is_newer_than_observation_during_inventory(flow, monkeypatch, state):
    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    requests.record_state("owner/web", 10, "OPEN", 20)

    async def view(*args, **kwargs):
        return json.dumps({**flow.pull, "state": state})

    monkeypatch.setattr("opswatch.reviews.run", view)
    await requests.refresh_states({}, 123)
    review = snapshot(flow.config)["pr_reviews"][0]
    assert review["pr_state"] == state.lower()
    assert not review["fix"]["available"]


def test_open_refresh_writes_one_row_across_revisions(flow):
    requests = flow.jobs.requests
    with flow.store.db as db:
        db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated) "
            "SELECT repository,github,base,number,status,created,updated FROM pr_reviews LIMIT 1",
            [()] * 500,
        )
    requests.record_state("owner/web", 10, "OPEN", 1_000_000_000)
    before = db.total_changes
    requests.record_state("OWNER/Web", 10, "OPEN", 3_000_000_000)
    assert db.total_changes - before == 1
    assert requests.record_state("owner/web", 10, "CLOSED", 2_000_000_000) == "stale_open"
    reviews = snapshot(flow.config)["pr_reviews"]
    assert len(reviews) == 20
    assert all(review["open_observed_at"] == 3 for review in reviews)


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_snapshot_uses_terminal_observation_for_unreconciled_revision(flow, state):
    flow.jobs.requests.record_state("owner/web", 10, state, 20)
    flow.save_review("web")
    with flow.store.db as db:
        db.execute("UPDATE pr_reviews SET comment_status='failed' WHERE pr_state IS NULL")
    dashboard = snapshot(flow.config)
    assert dashboard["review_failed_deliveries"] == 0
    reviews = dashboard["pr_reviews"]
    assert len(reviews) == 2
    assert all(r["pr_state"] == state.lower() and r["open_observed_at"] is None for r in reviews)
    assert not any(r["fix"]["available"] for r in reviews)


def test_new_revision_inherits_merge_and_cannot_reopen(flow):
    requests = flow.jobs.requests
    requests.record_state("owner/web", 10, "MERGED", 20)
    queued = requests.enqueue("web", 10)
    assert queued["pr_state"] == "merged"
    flow.save_review("web")
    requests.record_state("owner/web", 10, "OPEN", 30)
    reviews = snapshot(flow.config)["pr_reviews"]
    assert len(reviews) == 3
    assert all(r["pr_state"] == "merged" for r in reviews)
    assert not any((r.get("fix") or {}).get("available") for r in reviews)


async def test_stale_open_response_cannot_authorize_a_fix(flow, monkeypatch):
    async def delayed(argv, **options):
        response = await flow.run(argv, **options)
        if argv[:3] == ["gh", "pr", "view"]:
            flow.jobs.requests.record_state("owner/web", 10, "CLOSED", time.time_ns())
        return response

    monkeypatch.setattr(repairs, "run", delayed)
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "no longer open" in result["error"]
    assert not flow.prompts
    assert not flow.pushed()


async def test_closed_pr_lookups_rotate_within_scan_budget(flow, monkeypatch):
    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    for number in range(10, 18):
        if number != 10:
            flow.save_review("web", number)
        requests.record_state("owner/web", number, "CLOSED", 1)
    checked = []

    async def view(args, **kwargs):
        checked.append(int(args[3]))
        return json.dumps({"url": f"https://github.com/owner/web/pull/{args[3]}", "state": "CLOSED"})

    monkeypatch.setattr("opswatch.reviews.run", view)
    await requests.refresh_states({}, 123)
    assert len(checked) == 4
    await requests.refresh_states({}, 123)
    assert sorted(checked) == list(range(10, 18))


async def test_account_refresh_detects_merge_between_open_inventories(flow, monkeypatch):
    flow.store.set(ACCOUNT, {"account": "owner", "post_comments": True, "repositories": ["owner/web"]})
    flow.store.set(AUTO_SINCE, 123)
    requests = flow.jobs.requests
    flow.save_review("web")
    requests.record_state("owner/web", 10, "CLOSED", 1)

    async def view(*args, **kwargs):
        return json.dumps({**flow.pull, "state": "MERGED"})

    monkeypatch.setattr("opswatch.reviews.run", view)
    await requests.refresh_states({}, 123)
    reviews = snapshot(flow.config)["pr_reviews"]
    assert len(reviews) == 2
    assert all(review["pr_state"] == "merged" for review in reviews)


@pytest.mark.parametrize("account", [False, True])
@pytest.mark.parametrize(
    ("scenario", "lookups", "expected"),
    [("empty", 1, "merged"), ("interrupted", 0, "closed"), ("reopened", 0, None)],
)
async def test_watcher_refreshes_inventory(flow, monkeypatch, account, scenario, lookups, expected):
    from unittest.mock import AsyncMock

    from opswatch import auto_reviews
    from opswatch.owned_pulls import Pull

    flow.store.set(AUTO_SINCE, 123)
    flow.jobs.requests.record_state("owner/web", 10, "CLOSED", 1)
    if account:
        flow.store.set(ACCOUNT, {"account": "owner", "post_comments": True, "repositories": ["owner/web"]})

    async def discover(*args):
        if scenario == "reopened":
            if account:
                return "owner", {"owner/web": [Pull(10, 124, False, flow.head, "main")]}
            return [(124, 10, time.time_ns())]
        if scenario == "interrupted":
            flow.store.set(AUTO_SINCE, 456)
        return ("owner", {"owner/web": []}) if account else []

    view = AsyncMock(return_value=json.dumps({**flow.pull, "state": "MERGED"}))
    monkeypatch.setattr("opswatch.account_reviews.inventory", discover)
    monkeypatch.setattr(auto_reviews, "open_pulls", discover)
    monkeypatch.setattr("opswatch.reviews.run", view)
    monkeypatch.setattr(auto_reviews.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await auto_reviews._watch(flow.jobs.requests)
    assert view.await_count == lookups
    assert snapshot(flow.config)["pr_reviews"][0]["pr_state"] == expected


async def test_later_inventory_can_reopen_after_closure_during_first_repo(flow, monkeypatch):
    from opswatch import auto_reviews

    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    web = requests.destinations()[0]
    first = web.model_copy(update={"id": "first", "github": "owner/first"})
    monkeypatch.setattr(requests, "destinations", lambda: [first, web])

    async def discover(repo, since):
        if repo == first:
            requests.record_state("owner/web", 10, "CLOSED", time.time_ns())
            return []
        return [(124, 10, time.time_ns())]

    monkeypatch.setattr(auto_reviews, "open_pulls", discover)
    await requests.refresh_states(await auto_reviews.scan(requests), 123)
    assert snapshot(flow.config)["pr_reviews"][0]["fix"]["available"]


@pytest.mark.parametrize("account", [False, True])
async def test_refresh_rotates_past_dashboard_delivery_limit(flow, monkeypatch, account):
    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    if account:
        flow.store.set(ACCOUNT, {"account": "owner", "post_comments": True, "repositories": ["owner/web"]})
    for number in range(11, 70):
        flow.save_review("web", number)
    with flow.store.db as db:
        db.execute("UPDATE pr_reviews SET comment_status='failed'")
    before = snapshot(flow.config)
    assert before["review_failed_deliveries"] == 60
    assert {r["number"] for r in before["pr_reviews"]} == set(range(50, 70))
    checked = []

    async def view(args, **kwargs):
        number = int(args[3])
        checked.append(number)
        state = "MERGED" if number == 49 else "OPEN"
        return json.dumps({"url": f"https://github.com/owner/web/pull/{number}", "state": state})

    monkeypatch.setattr("opswatch.reviews.run", view)
    for _ in range(10):
        previous = len(checked)
        await requests.refresh_states({("owner/web", n): time.time_ns() for n in range(50, 70)}, 123)
        assert len(checked) - previous == 4
    assert sorted(checked) == list(range(10, 50))
    assert snapshot(flow.config)["review_failed_deliveries"] == 59


async def test_inventory_cancellation_between_committed_batches(flow):
    from opswatch.reviews import STATE_BATCH_SIZE

    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    numbers = range(10, 10 + STATE_BATCH_SIZE * 3)
    for number in numbers[1:]:
        flow.save_review("web", number)
    with flow.store.db as db:
        db.execute("UPDATE pr_reviews SET pr_state='closed'")
    keys = {("owner/web", number): time.time_ns() for number in numbers}
    matches, _ = await requests._refresh_targets(keys)
    task = asyncio.create_task(requests._apply_inventory(matches, keys, 123))
    await asyncio.sleep(0)
    assert not db.in_transaction
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    states = [row[0] for row in db.execute("SELECT pr_state FROM pr_reviews ORDER BY number")]
    assert states == [None] * STATE_BATCH_SIZE + ["closed"] * (2 * STATE_BATCH_SIZE)


async def test_history_selection_allows_heartbeat_and_limits_lookups(flow, monkeypatch):
    import threading

    requests = flow.jobs.requests
    flow.store.set(AUTO_SINCE, 123)
    with flow.store.db as db:
        db.executemany(
            "INSERT INTO pr_reviews(repository,github,base,number,status,pr_state,created,updated) "
            "VALUES('web','owner/web','main',?,'blocked','closed',1,1)",
            [(number,) for number in range(11, 1011)],
        )
    loop = asyncio.get_running_loop()
    heartbeat = threading.Event()
    select = requests._select_targets
    calls = []

    def check_heartbeat(reader, *args):
        assert reader is not db
        loop.call_soon_threadsafe(heartbeat.set)
        assert heartbeat.wait(timeout=3)
        # Abort a full history walk or sort, even if only four results are returned.
        reader.set_progress_handler(lambda: 1, 2000)
        return select(reader, *args)

    async def view(args, **kwargs):
        calls.append(args[3])
        return json.dumps({"url": f"https://github.com/owner/web/pull/{args[3]}", "state": "CLOSED"})

    monkeypatch.setattr(PullRequests, "_select_targets", staticmethod(check_heartbeat))
    monkeypatch.setattr("opswatch.reviews.run", view)
    await requests.refresh_states({}, 123)
    await requests.refresh_states({}, 123)
    assert calls == [str(number) for number in range(10, 18)]
    requests._state_cursor = ("owner/web", 1008)
    await requests.refresh_states({}, 123)
    assert calls[-4:] == ["1009", "1010", "10", "11"]


async def test_cancelled_fix_lookup_cannot_settle_reviews(flow, monkeypatch):
    async def delayed(argv, **options):
        if argv[:3] == ["gh", "pr", "view"]:
            flow.jobs.cancel("FX-0001")
            return json.dumps({**flow.pull, "state": "CLOSED"})
        return await flow.run(argv, **options)

    monkeypatch.setattr(repairs, "run", delayed)
    result = await flow.execute()
    assert result["status"] == "cancelled"
    assert snapshot(flow.config)["pr_reviews"][0]["pr_state"] is None
    assert not flow.prompts
    assert not flow.pushed()


async def test_fix_reloads_metadata_after_stale_closure(flow, monkeypatch):
    stale = True

    async def delayed(argv, **options):
        nonlocal stale
        if stale and argv[:3] == ["gh", "pr", "view"]:
            stale = False
            flow.jobs.requests.record_state("owner/web", 10, "OPEN", time.time_ns())
            return json.dumps({"url": flow.pull["url"], "state": "CLOSED"})
        return await flow.run(argv, **options)

    monkeypatch.setattr(repairs, "run", delayed)
    flow.edits = [("value = 3\n", {})]
    result = await flow.execute()
    assert result["status"] == "pushed", result
    assert not stale


def test_verified_merge_is_terminal_even_when_lookup_started_earlier(flow):
    requests = flow.jobs.requests
    flow.save_review("web")
    requests.record_state("owner/web", 10, "OPEN", 20)
    requests.record_state("owner/web", 10, "MERGED", 10)
    reviews = snapshot(flow.config)["pr_reviews"]
    assert len(reviews) == 2
    assert all(review["pr_state"] == "merged" for review in reviews)
    assert not any(review["fix"]["available"] for review in reviews)


async def test_fix_rechecks_head_when_open_response_predates_reopening(flow, monkeypatch):
    lookups = []

    async def delayed(argv, **options):
        if argv[:3] != ["gh", "pr", "view"]:
            return await flow.run(argv, **options)
        lookups.append(argv)
        if len(lookups) == 1:
            requests = flow.jobs.requests
            requests.record_state("owner/web", 10, "CLOSED", time.time_ns())
            requests.record_state("owner/web", 10, "OPEN", time.time_ns())
            return json.dumps(flow.pull)
        return json.dumps({**flow.pull, "headRefOid": "b" * 40})

    monkeypatch.setattr(repairs, "run", delayed)
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "newer commits" in result["error"]
    assert len(lookups) == 2
    assert not flow.prompts
    assert not flow.pushed()
