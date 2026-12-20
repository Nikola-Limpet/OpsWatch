"""Exercise comment publication without calling GitHub or starting a reviewer."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from opswatch.review_comment import StaleReview, publish_review

HEAD = "a" * 40
BASE_SHA = "b" * 40
ACTOR = {"id": 7, "login": "Owner"}
PULL = {
    "number": 17,
    "base": {"repo": {"full_name": "owner/web"}, "ref": "main", "sha": BASE_SHA},
    "head": {"sha": HEAD},
    "draft": False,
    "state": "open",
}
BUGS = {
    "role": "bugs",
    "round": 1,
    "verdict": "changes_requested",
    "summary": "Missing prices produce an incorrect total.",
    "findings": ["cart.py:7 uses a default price of 1. Add a missing-price test."],
}
QUALITY = {"role": "quality", "verdict": "pass", "summary": "Clear tests.", "findings": []}
MARKER = f"<!-- opswatch:pr-review:{HEAD}:{BASE_SHA} -->"
LEGACY_MARKER = f"<!-- opswatch:pr-review:{HEAD} -->"
OTHER_BASE_MARKER = f"<!-- opswatch:pr-review:{HEAD}:{'c' * 40} -->"
POSTED = {
    "id": 42,
    "user": ACTOR,
    "state": "COMMENTED",
    "body": f"OpsWatch review\n\n{MARKER}",
    "commit_id": HEAD,
}
URL = "https://github.com/owner/web/pull/17#pullrequestreview-42"
ENDPOINT = "repos/owner/web/pulls/17"


@pytest.fixture
def github(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr("opswatch.review_comment.run", client)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "private-bot-token")
    return client


def respond(client, *records):
    client.side_effect = [item if isinstance(item, Exception) else json.dumps(item) for item in records]


def history_page(page=1):
    return [dict(POSTED, id=page * 100 + i, body="earlier comment") for i in range(100)]


async def publish(*, github="owner/web", number=17, head=HEAD, results=None, authorized=lambda: True):
    return await publish_review(
        "owner",
        github,
        number,
        head,
        results if results is not None else [BUGS, QUALITY],
        base="main",
        base_sha=BASE_SHA,
        authorized=authorized,
    )


async def test_reviews_are_one_commit_pinned_comment_under_the_authenticated_account(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    assert await publish() == URL
    account, check, recheck, pull, post = github.await_args_list
    for call in github.await_args_list:
        assert call.args[0][:4] == ["gh", "api", "--hostname", "github.com"]
        assert call.kwargs["env"]["GH_HOST"] == "github.com"
        assert "TELEGRAM_BOT_TOKEN" not in call.kwargs["env"]
    assert account.args[0][-1] == "user"
    assert check.args[0][-1] == ENDPOINT + "/reviews?per_page=100&page=1"
    assert recheck.args[0][-1] == "user"
    assert pull.args[0][-1] == ENDPOINT
    assert post.args[0][4:] == [ENDPOINT + "/reviews", "--method", "POST", "--input", "-"]
    data = json.loads(post.kwargs["stdin"])
    assert set(data) == {"commit_id", "body", "event"}
    assert data["commit_id"] == HEAD
    assert data["event"] == "COMMENT"
    body = data["body"]
    assert body.endswith(MARKER)
    assert "Partial review" not in body
    assert "Bug review · Changes suggested" in body
    assert "Code quality · No findings" in body
    assert BUGS["findings"][0] in body
    assert QUALITY["summary"] in body


async def test_partial_review_discloses_omissions_and_limits_both_verdicts(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    reviews = [dict(record, coverage_limited=True) for record in (QUALITY, BUGS)]
    assert await publish(results=reviews) == URL
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert body.index("> **Partial review**") < body.index("### Bug review")
    assert "Please inspect those changes manually" in body
    assert "Bug review · Changes suggested in reviewed code" in body
    assert "Code quality · No findings in reviewed code" in body
    assert BUGS["findings"][0] in body
    assert body.endswith(MARKER)


async def test_explicit_full_coverage_matches_legacy_records(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    assert await publish(results=[dict(BUGS, coverage_limited=False), QUALITY]) == URL
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert "Partial review" not in body
    assert "in reviewed code" not in body


async def test_sensitive_summaries_and_findings_are_scrubbed_before_truncation(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    secret = "glpat-exampletoken"
    bugs = dict(BUGS, summary="Hidden " + "x" * 700 + secret, findings=[f"cart.py:7 contains {secret}"])
    assert await publish(results=[bugs, dict(QUALITY, summary=f"Hidden {secret}")]) == URL
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert "Hidden" not in body
    assert secret not in body
    assert body.count("[redacted]") == 3
    assert "`cart.py:7 [redacted]`" in body


async def test_private_fields_paths_mentions_and_commands_are_not_forwarded(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    summary = "private-bot-token @someone token=sesame /home/owner/key ghp_1234567890"
    injected = "a.py:3\n```\n/merge\n<img src='https://example.org/private'>"
    result = dict(BUGS, summary=summary, findings=[injected], preferences="private-notes")
    assert await publish(results=[QUALITY, result]) == URL
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    for term in ["private", "@someone", "sesame", "home/owner", "ghp_", "```", "/merge", "https://"]:
        assert term not in body
    assert "[redacted]" in body
    assert "a.py:3" in body


@pytest.mark.parametrize(
    "destination",
    [
        {"github": "other/web"},
        {"github": "owner/.."},
        {"github": "owner/web/../../issues"},
        {"github": "owner/web?query"},
        {"head": HEAD + "\n"},
        {"number": True},
        {"number": 0},
    ],
)
async def test_invalid_destination_is_rejected_before_network_access(github, destination):
    with pytest.raises(StaleReview):
        await publish(**destination)
    github.assert_not_awaited()


@pytest.mark.parametrize(
    "results",
    [
        [],
        [BUGS, BUGS],
        [BUGS, {}],
        [BUGS, dict(QUALITY, verdict="blocked")],
        [dict(BUGS, coverage_limited=True), dict(QUALITY, coverage_limited=True, verdict="blocked")],
        [dict(BUGS, coverage_limited=True), QUALITY],
        [dict(BUGS, coverage_limited=False), dict(QUALITY, coverage_limited=True)],
        [dict(BUGS, coverage_limited=1), dict(QUALITY, coverage_limited=True)],
        [BUGS, dict(QUALITY, coverage_limited=0)],
        [dict(BUGS, coverage_limited="false"), dict(QUALITY, coverage_limited="false")],
        [dict(BUGS, coverage_limited=None), dict(QUALITY, coverage_limited=None)],
        [BUGS, dict(QUALITY, verdict="approve")],
        [BUGS, dict(QUALITY, findings=["inconsistent"])],
    ],
)
async def test_incomplete_or_blocked_reviews_are_local_only(github, results):
    with pytest.raises(ValueError):
        await publish(results=results)
    github.assert_not_awaited()


async def test_changed_github_identity_cannot_publish(github):
    respond(github, {"id": 8, "login": "other"})
    with pytest.raises(StaleReview):
        await publish()
    github.assert_awaited_once()


@pytest.mark.parametrize(
    "changed",
    [
        {"draft": True},
        {"state": "closed"},
        {"head": {"sha": "b" * 40}},
        {"base": PULL["base"] | {"repo": {"full_name": "owner/renamed"}}},
        {"base": PULL["base"] | {"ref": "release"}},
        {"base": PULL["base"] | {"sha": "d" * 40}},
        {"number": 18},
        {"head": None},
    ],
)
async def test_current_pr_is_rechecked_immediately_before_posting(github, changed):
    respond(github, ACTOR, [], ACTOR, PULL | changed)
    with pytest.raises(StaleReview):
        await publish()
    assert all("--method" not in call.args[0] for call in github.await_args_list)


@pytest.mark.parametrize("changed", [dict(ACTOR, id=8), dict(ACTOR, login="other")])
async def test_account_switch_during_pagination_prevents_publication(github, changed):
    respond(github, ACTOR, history_page(), [], changed)
    with pytest.raises(StaleReview, match="account changed"):
        await publish()
    assert github.await_args_list[-2].args[0][-1].endswith("&page=2")
    assert github.await_args.args[0][-1] == "user"
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_authorization_revoked_during_pagination_prevents_publication(github):
    allowed = True

    async def read(argv, **kwargs):
        nonlocal allowed
        path = argv[-1]
        if path.endswith("&page=2"):
            allowed = False
            return "[]"
        if path.endswith("&page=1"):
            return json.dumps(history_page())
        return json.dumps({"user": ACTOR, ENDPOINT: PULL}[path])

    github.side_effect = read
    with pytest.raises(StaleReview, match="no longer authorized"):
        await publish(authorized=lambda: allowed)
    assert not allowed
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_full_final_history_page_without_receipt_defers_delivery(github, monkeypatch):
    monkeypatch.setattr("opswatch.review_comment._MAX_HISTORY_PAGES", 2)
    respond(github, ACTOR, history_page(), history_page(2))
    with pytest.raises(RuntimeError, match="page limit"):
        await publish()
    assert github.await_count == 3
    assert github.await_args.args[0][-1].endswith("&page=2")
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_history_timeout_interrupts_pending_page_and_defers_delivery(github, monkeypatch):
    # The zero budget expires at the first suspension, here during the second page.
    monkeypatch.setattr("opswatch.review_comment._HISTORY_TIMEOUT", 0)

    async def read(argv, **kwargs):
        if argv[-1] == "user":
            return json.dumps(ACTOR)
        if argv[-1].endswith("&page=1"):
            return json.dumps(history_page())
        await asyncio.sleep(0)
        return "[]"

    github.side_effect = read
    with pytest.raises(RuntimeError, match="history timed out"):
        await publish()
    assert github.await_args.args[0][-1].endswith("&page=2")
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_lost_response_recovers_own_comment_on_later_page_without_reposting(github, monkeypatch):
    monkeypatch.setattr("opswatch.review_comment._MAX_HISTORY_PAGES", 2)
    respond(github, ACTOR, [], ACTOR, PULL, TimeoutError("private response"))
    with pytest.raises(RuntimeError, match="GitHub review request failed") as caught:
        await publish()
    assert "private" not in str(caught.value)
    different_actor = dict(POSTED, user={"id": 88, "login": "owner"})
    different_commit = dict(POSTED, commit_id="b" * 40)
    first, last = history_page(), history_page(2)
    first[:3] = [different_actor, different_commit, dict(POSTED, id=41, body=OTHER_BASE_MARKER)]
    last[-1] = dict(POSTED, html_url="https://untrusted.example")
    respond(github, ACTOR, first, last)
    assert await publish(authorized=lambda: False) == URL
    assert github.await_args.args[0][-1].endswith("&page=2")
    assert sum("--method" in call.args[0] for call in github.await_args_list) == 1


async def test_same_head_with_different_base_gets_a_fresh_review(github):
    previous = dict(POSTED, id=41, body=OTHER_BASE_MARKER)
    respond(github, ACTOR, [previous], ACTOR, PULL, POSTED)
    assert await publish() == URL
    assert json.loads(github.await_args.kwargs["stdin"])["body"].endswith(MARKER)


async def test_same_head_with_legacy_receipt_skips_ambiguous_delivery(github):
    legacy = dict(POSTED, body=f"Previous review\n\n{LEGACY_MARKER}\n")
    respond(github, ACTOR, [legacy])
    with pytest.raises(StaleReview, match="did not record its base"):
        await publish()
    assert github.await_count == 2
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_different_base_cannot_confirm_a_new_post(github):
    respond(github, ACTOR, [], ACTOR, PULL, dict(POSTED, body=OTHER_BASE_MARKER))
    with pytest.raises(RuntimeError, match="did not confirm"):
        await publish()


async def test_repeated_history_page_cannot_trigger_a_duplicate_write(github):
    page = history_page()
    respond(github, ACTOR, page, page)
    with pytest.raises(RuntimeError, match="repeated"):
        await publish()
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_unrelated_comments_never_suppress_an_eligible_review(github):
    existing = [
        dict(POSTED, id=1, body="ordinary conversation"),
        dict(POSTED, id=2, state="PENDING"),
        dict(POSTED, id=3, body=None, state="APPROVED"),
        dict(POSTED, id=4, body=None, user={"id": 88}),
        dict(POSTED, id=5, body=None, commit_id="b" * 40),
        dict(POSTED, id=6, body=LEGACY_MARKER, user={"id": 88}),
        dict(POSTED, id=7, body=LEGACY_MARKER, commit_id="d" * 40),
    ]
    respond(github, ACTOR, existing, ACTOR, PULL, POSTED)
    assert await publish() == URL
    assert "--method" in github.await_args.args[0]


@pytest.mark.parametrize("invalid", [[{}], {}, None, "private payload", history_page() + [POSTED]])
async def test_invalid_delivery_history_prevents_writes(github, invalid):
    respond(github, ACTOR, invalid)
    with pytest.raises(RuntimeError) as caught:
        await publish()
    assert "private" not in str(caught.value)
    assert all("--method" not in call.args[0] for call in github.await_args_list)


@pytest.mark.parametrize("missing", ["user", "commit_id", "state", "body"])
async def test_short_history_page_with_missing_receipt_field_defers_delivery(github, missing):
    incomplete = POSTED.copy()
    del incomplete[missing]
    respond(github, ACTOR, [dict(POSTED, id=1, state="APPROVED", body=None), incomplete])
    with pytest.raises(RuntimeError, match="GitHub review"):
        await publish()
    assert github.await_count == 2
    assert all("--method" not in call.args[0] for call in github.await_args_list)


@pytest.mark.parametrize(
    "changed",
    [
        {"user": None},
        {"user": []},
        {"user": {}},
        {"user": {"id": True}},
        {"user": {"id": "7"}},
        {"user": {"id": 0}},
        {"commit_id": None},
        {"commit_id": [HEAD]},
        {"commit_id": HEAD[:8]},
        {"commit_id": "z" * 40},
        {"state": None},
        {"state": []},
        {"state": "unknown"},
        {"body": None},
        {"body": [MARKER]},
    ],
)
async def test_malformed_receipt_on_later_page_defers_delivery(github, changed):
    respond(github, ACTOR, history_page(), [POSTED | changed])
    with pytest.raises(RuntimeError, match="GitHub review"):
        await publish()
    assert github.await_args.args[0][-1].endswith("&page=2")
    assert all("--method" not in call.args[0] for call in github.await_args_list)


async def test_ambiguous_post_is_not_reported_as_delivered(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED | {"user": {"id": 99}})
    with pytest.raises(RuntimeError, match="did not confirm"):
        await publish()


@pytest.mark.parametrize(
    "change",
    [
        {"completed": 1},
        {"files": False},
        {"omitted_files": 1},
        {"masked_lines": 1},
        {"batches": "2"},
        {"completed": 3},
    ],
)
async def test_incomplete_or_inconsistent_batch_counts_prevent_publication(github, change):
    progress = dict(batches=2, completed=2, files=3, omitted_files=0, masked_lines=0)
    records = [dict(r, coverage_limited=False, review_progress=progress) for r in [BUGS, QUALITY]]
    records[1]["review_progress"] = progress | change
    with pytest.raises(ValueError):
        await publish(results=records)
    records[0]["review_progress"] = progress | change
    with pytest.raises(ValueError):
        await publish(results=records)
    github.assert_not_awaited()


async def test_combined_comment_fits_after_escaping_all_findings(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    progress = dict(batches=4, completed=4, files=5, omitted_files=1, masked_lines=1)
    records = [
        dict(
            BUGS,
            role=role,
            coverage_limited=True,
            review_progress=progress,
            findings=[f"app.py:{n} " + "@🌱" * 280 for n in range(20)],
        )
        for role in ("bugs", "quality")
    ]
    await publish(results=records)
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert len(body.encode()) < 65536
    assert body.count("app.py:19") == 2
    assert "@" not in body
    assert "1 file excluded" in body
    assert "1 line masked" in body
    assert body.endswith(MARKER)
