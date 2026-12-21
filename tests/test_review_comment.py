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
    assert "| Bug review | ⚠️ Changes suggested |" in body
    assert "| Code quality | ✅ No findings |" in body
    assert "`cart.py:7` · *Bug review*<br>uses a default price of 1. Add a missing-price test." in body
    assert QUALITY["summary"] in body


async def test_partial_review_discloses_omissions_and_limits_both_verdicts(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    reviews = [dict(record, coverage_limited=True) for record in (QUALITY, BUGS)]
    assert await publish(results=reviews) == URL
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert body.index("> **Partial review.**") < body.index("Bug review")
    assert "Please inspect those changes manually" in body
    assert "| Bug review | ⚠️ Changes suggested in reviewed code |" in body
    assert "| Code quality | ✅ No findings in reviewed code |" in body
    assert "`cart.py:7` · *Bug review*<br>uses a default price of 1. Add a missing-price test." in body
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
    assert body.count(r"\[redacted\]") == 3
    assert r"`cart.py:7` · *Bug review*<br>\[redacted\]" in body


async def test_private_fields_paths_mentions_and_commands_are_not_forwarded(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    summary = "private-bot-token @someone token=sesame /home/owner/key ghp_1234567890"
    injected = "a.py:3\n```\n/merge\n<img src='https://example.org/private'>"
    result = dict(BUGS, summary=summary, findings=[injected], preferences="private-notes")
    assert await publish(results=[QUALITY, result]) == URL
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    for term in ["private", "@someone", "sesame", "home/owner", "ghp_", "/merge", "https://"]:
        assert term not in body
    assert r"\[redacted\]" in body
    assert "a.py:3" in body
    assert body.count("```") == 2  # Only the controller's own fence.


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
        {"filtered_files": 1},
        {"binary_files": 1},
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
            findings=[f"app.py:{n} {role} " + "@🌱" * 280 for n in range(20)],
        )
        for role in ("bugs", "quality")
    ]
    await publish(results=records)
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert len(body.encode()) < 65536
    assert "35 more findings" in body
    assert body.index("app.py:4") < body.index("35 more findings") < body.index("app.py:5")
    assert body.count("`app.py:19`") == 2 and "@" not in body
    assert "1 file excluded" in body and "1 line masked" in body
    assert body.endswith(MARKER)


async def test_ranked_comment_combines_matching_reports_and_keeps_distinct_defects(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    shared = "src/app.py:8 — Missing guard. Fix: Check input. Verify: Test a missing value."
    bugs = dict(
        BUGS,
        findings=[
            "[Low][Testing] tests/app.py:3 — Add boundary cases.",
            "[Medium][Security] " + shared,
            "legacy note",
        ],
    )
    quality = dict(
        BUGS,
        role="quality",
        findings=[
            "[High][Correctness] " + shared,
            "[Medium][Reliability] src/app.py:8 — Retry fails.",
        ],
    )
    await publish(results=[quality, bugs])
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert "4 findings (1 high, 1 medium, 1 low, 1 unrated)" in body
    assert body.count("<br>Missing guard") == body.count("Both reviewers") == 1
    assert "1. 🔴 **High · Security** · `src/app.py:8` · *Both reviewers*<br>Missing guard." in body
    assert (
        body.index("Missing guard")
        < body.index("Retry fails")
        < body.index("Add boundary")
        < body.index("legacy note")
    )
    assert body.endswith(MARKER)


async def test_untrusted_markdown_and_duplicate_redactions_stay_inert(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    raw = "a.py:1 — **bold** [link](target) #123 </details> @user\n" + MARKER
    await publish(results=[dict(BUGS, findings=[raw, "a.py:2 [redacted]", "a.py:2 [redacted]"]), QUALITY])
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    # Text inside the fenced prompt is literal. Everything else must be escaped.
    before, prompt, after = body.split("```")
    assert "[at]user" in prompt and "</details>" not in prompt and "<!--" not in prompt
    body = before + after
    assert body.count(MARKER) == 1
    assert body.count("<details>") == body.count("</details>") == 3
    assert body.count("`a.py:2`") == 2
    assert r"\*\*bold\*\*" in body and r"\#123" in body
    assert "[link](" not in body and "@user" not in body


async def test_security_coverage_is_visible_once_and_incomplete_checks_stay_local(github):
    checks = dict(access="reviewed", privacy="reviewed", delivery="unaffected")
    with pytest.raises(ValueError):
        await publish(results=[BUGS, dict(QUALITY, security=checks | {"access": "incomplete"})])
    github.assert_not_awaited()
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    await publish(results=[BUGS, dict(QUALITY, security=checks)])
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert body.count("| Security · Access control | ✅ No findings |") == 1
    assert "| Security · Build and dependencies | ➖ Not affected |" in body


async def test_file_level_locations_and_long_reports_keep_distinct_evidence(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    prefix = "[Low][Testing] Makefile — " + "a" * 710
    await publish(results=[dict(BUGS, findings=[prefix + "one", prefix + "two"]), QUALITY])
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert body.count("`Makefile` · ") == 2
    assert "2 findings" in body


@pytest.mark.parametrize("count", [0, -1, 4, False, None, "1"])
async def test_invalid_local_warning_counts_never_reach_github(github, count):
    progress = dict(batches=1, completed=1, files=3, omitted_files=1, masked_lines=0, flagged_files=count)
    reviews = [dict(r, coverage_limited=True, review_progress=progress) for r in (BUGS, QUALITY)]
    with pytest.raises(ValueError):
        await publish(results=reviews)
    github.assert_not_awaited()


HIGH = "[High][Correctness] a.py:1 — Wrong total. Fix: Round once. Verify: Test cents."
SECURITY = "[High][Security] a.py:2 — Unscoped query. Fix: Filter by owner. Verify: Test access."
MEDIUM = "[Medium][Security] a.py:3 — Verbose error. Fix: Hide it. Verify: Test output."
LOW = "[Low][Testing] a.py:4 — No boundary test. Fix: Add one. Verify: Run it."


@pytest.mark.parametrize(
    ("findings", "limited", "score", "advice"),
    [
        ([], False, 5, "Looks ready to merge"),
        ([], True, 4, "part of the PR was not reviewed"),
        ([LOW, LOW.replace("a.py:4", "b.py:9")], False, 4, "Minor points"),
        ([LOW, MEDIUM], True, 3, "Review the findings"),
        (["a.py:1 legacy finding"], False, 3, "Review the findings"),
        ([LOW, HIGH], False, 2, "Fix before merging"),
        ([SECURITY], False, 1, "Do not merge"),
        ([HIGH, HIGH.replace("a.py:1", "b.py:1")], False, 1, "Do not merge"),
    ],
)
async def test_score_follows_published_rules(github, findings, limited, score, advice):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    verdict = "changes_requested" if findings else "pass"
    bugs = dict(BUGS, verdict=verdict, findings=findings)
    await publish(results=[dict(record, coverage_limited=limited) for record in (bugs, QUALITY)])
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    heading = next(line for line in body.splitlines() if line.startswith("### "))
    assert f"Merge confidence {score}/5" in heading and advice in heading
    assert "■" * score + "□" * (5 - score) in body
    assert "not an approval" in body
    assert ("Prompt for a coding agent" in body) == bool(findings)


async def test_possible_credentials_lower_the_score_without_any_finding(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    progress = dict(batches=1, completed=1, files=3, omitted_files=1, masked_lines=0, flagged_files=1)
    passed = dict(BUGS, verdict="pass", findings=[])
    await publish(
        results=[dict(r, coverage_limited=True, review_progress=progress) for r in (passed, QUALITY)]
    )
    body = json.loads(github.await_args.kwargs["stdin"])["body"]
    assert "Merge confidence 1/5 · Do not merge yet" in body
    assert "Possible credential material" in body


async def test_agent_prompt_lists_ranked_findings_as_unverified_notes(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    await publish(results=[dict(BUGS, findings=[LOW, HIGH]), QUALITY])
    prompt = json.loads(github.await_args.kwargs["stdin"])["body"].split("```")[1]
    assert "unverified notes" in prompt
    assert "1. " + HIGH in prompt and "2. " + LOW in prompt


def anchored(findings, anchors, **values):
    return dict(BUGS, findings=findings, anchors=anchors, **values)


def payload(call):
    return json.loads(call.kwargs["stdin"])


async def test_findings_appear_on_their_exact_lines_without_repeating_details(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    anchors = {"a.py:1": "LEFT", "a.py:2": "RIGHT", "a.py:4": "RIGHT"}
    await publish(results=[anchored([SECURITY, HIGH, MEDIUM, LOW], anchors), QUALITY])
    data = payload(github.await_args)
    # MEDIUM has no confirmed line. LOW has one, but stays in the summary.
    assert [(c["path"], c["line"], c["side"]) for c in data["comments"]] == [
        ("a.py", 2, "RIGHT"),
        ("a.py", 1, "LEFT"),
    ]
    assert data["comments"][0]["body"] == (
        "🔴 **High · Security** · *Bug review*\n\nUnscoped query.\n\n"
        "**Fix** · Filter by owner.\n\n**Verify** · Test access."
    )
    summary = data["body"].split("<details>")[0]
    assert "Unscoped query." in summary and "Filter by owner" not in summary
    assert summary.count("are in the inline comment") == 2
    assert "**Fix** · Hide it." in summary and "**Fix** · Add one." in summary
    assert data["event"] == "COMMENT"


async def test_rejected_lines_fall_back_to_the_complete_summary(github):
    rejected = RuntimeError("gh exited 1: gh: Validation Failed (HTTP 422)")
    respond(github, ACTOR, [], ACTOR, PULL, rejected, ACTOR, PULL, POSTED)
    assert await publish(results=[anchored([HIGH], {"a.py:1": "RIGHT"}), QUALITY]) == URL
    data = payload(github.await_args)
    assert "comments" not in data
    assert "**Fix** · Round once." in data["body"] and "inline comment" not in data["body"]


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("gh exited 1: (HTTP 502)")])
async def test_uncertain_inline_delivery_is_never_posted_twice(github, error):
    respond(github, ACTOR, [], ACTOR, PULL, error)
    with pytest.raises(RuntimeError, match="request failed"):
        await publish(results=[anchored([HIGH], {"a.py:1": "RIGHT"}), QUALITY])
    assert sum("--method" in call.args[0] for call in github.await_args_list) == 1


async def test_fallback_rechecks_the_pr_and_a_second_rejection_stops(github):
    rejected = RuntimeError("gh exited 1: (HTTP 422)")
    results = [anchored([HIGH], {"a.py:1": "RIGHT"}), QUALITY]
    respond(github, ACTOR, [], ACTOR, PULL, rejected, ACTOR, PULL | {"state": "closed"})
    with pytest.raises(StaleReview):
        await publish(results=results)
    respond(github, ACTOR, [], ACTOR, PULL, rejected, ACTOR, PULL, rejected)
    with pytest.raises(RuntimeError, match="rejected"):
        await publish(results=results)


@pytest.mark.parametrize(
    "anchors", [None, [], "a.py:1", {"a.py:1": "BOTH"}, {"a.py:1": ["LEFT"]}, {"b.py:1": "RIGHT"}]
)
async def test_unconfirmed_positions_stay_in_the_summary(github, anchors):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    await publish(results=[anchored([HIGH], anchors), QUALITY])
    assert "comments" not in payload(github.await_args)


async def test_inline_comments_are_capped_and_escaped(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    text = "[High][Correctness] a.py:{} — @user **x** </b> ghp_1234567890abc. Fix: A. Verify: B."
    progress = dict(batches=2, completed=2, files=3, omitted_files=0, masked_lines=0)
    shared = dict(coverage_limited=False, review_progress=progress)
    safe = [text.replace("ghp_1234567890abc", str(n)).format(n) for n in range(1, 16)]
    bugs = anchored(safe, {f"a.py:{n}": "RIGHT" for n in range(1, 16)}, **shared)
    await publish(results=[bugs, dict(QUALITY, **shared)])
    data = payload(github.await_args)
    assert len(data["comments"]) == 10
    assert all("@" not in c["body"] and r"\*\*x\*\*" in c["body"] for c in data["comments"])
    assert data["body"].count("are in the inline comment") == 10
    assert data["body"].count("**Fix** · A.") == 5


async def test_two_reports_of_one_defect_share_a_single_thread(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    other = "[Medium][Correctness] a.py:1 — Cents drift. Fix: Use integers. Verify: Add totals."
    anchors = {"a.py:1": "RIGHT", "a.py:2": "RIGHT"}
    bugs = anchored([HIGH], anchors)
    quality = anchored([other, MEDIUM.replace("a.py:3", "a.py:1")], anchors, role="quality")
    await publish(results=[bugs, quality])
    data = payload(github.await_args)
    # A different category on the same line is a separate concern.
    assert "2 findings (1 high, 1 medium)" in data["body"]
    assert "Merge confidence 2/5" in data["body"]
    assert len(data["comments"]) == 2
    shared = data["comments"][0]["body"]
    assert "*Both reviewers*" in shared and "Wrong total." in shared
    assert shared.index("<summary>Code quality notes</summary>") < shared.index("Cents drift.")
    assert "Cents drift." in data["body"].split("```")[1]


async def test_paired_reports_without_a_line_keep_both_descriptions_in_the_summary(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    other = "[High][Correctness] a.py:1 — Cents drift. Fix: Use integers. Verify: Add totals."
    await publish(results=[dict(BUGS, findings=[HIGH]), dict(BUGS, role="quality", findings=[other])])
    data = payload(github.await_args)
    assert "comments" not in data
    summary = data["body"].split("```")[0]
    assert "*Code quality also reported* · Cents drift." in summary
    assert "**Fix** · Use integers." in summary
    assert "**Verify** · Add totals." in summary
    assert "Merge confidence 1/5" in summary
    assert "Two high severity reports" in summary


@pytest.mark.parametrize("mask", ["[redacted]", "[line omitted]", "[omitted]"])
async def test_withheld_findings_do_not_collapse_to_one_concern(github, mask):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    masked = HIGH.replace("Wrong total.", mask)
    await publish(results=[dict(BUGS, role=role, findings=[masked]) for role in ("bugs", "quality")])
    summary = payload(github.await_args)["body"].split("```")[0]
    assert "2 findings (2 high)" in summary
    assert "Both reviewers" not in summary


async def test_same_line_reports_omit_only_duplicate_instructions_in_summary(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    other = HIGH.replace("Wrong total", "Off by a cent").replace("Test cents", "Test refunds")
    await publish(results=[dict(BUGS, findings=[HIGH]), dict(BUGS, role="quality", findings=[other])])
    summary = payload(github.await_args)["body"].split("```")[0]
    assert summary.count("**Fix** · Round once.") == 1
    assert "**Verify** · Test cents." in summary
    assert "**Verify** · Test refunds." in summary


async def test_one_reviewer_can_report_two_defects_on_a_line(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    await publish(results=[dict(BUGS, findings=[HIGH, HIGH.replace("Wrong total", "Overflow")]), QUALITY])
    assert "2 findings (2 high)" in payload(github.await_args)["body"]


async def test_route_templates_survive_deduplication_without_revealing_private_paths(github):
    respond(github, ACTOR, [], ACTOR, PULL, POSTED)
    detail = "src/api.py:12 — POST /api/orders misses a check. Fix: Require a session. Verify: Expect 401."
    records = [
        dict(
            BUGS, role=role, findings=[f"[{severity}][Security] {detail}"], anchors={"src/api.py:12": "RIGHT"}
        )
        for role, severity in (("quality", "High"), ("bugs", "Medium"))
    ]
    await publish(results=records)
    data = payload(github.await_args)
    assert "1 finding (1 high)" in data["body"] and "Both reviewers" in data["body"]
    assert len(data["comments"]) == 1 and "POST /api/orders" in data["comments"][0]["body"]
    assert "POST /api/orders" in data["body"].split("```")[1]


@pytest.mark.parametrize(
    "path",
    [
        "/home/person/temp.txt",
        "/Users/person/file",
        "/etc/passwd",
        "/var/run/key",
        r"C:\Users\person",
        "/private/log",
        "/tmp/log",
        "/api/../private",
        "/api/customers/alice",
        "/api/users/private",
        "/api/orders?account=value",
        "/api/v1/44201",
        "/api/users#test",
        "/api/.env",
        "//internal/api/orders",
        "/merge",
    ],
)
def test_comment_redaction_still_hides_arbitrary_paths_identifiers_and_commands(path):
    from opswatch.review_comment import _clean

    assert _clean(f"Look at {path} now.") == "Look at [redacted] now."


@pytest.mark.parametrize("route", ["/healthz", "/api/orders", "/api/v1/users/{id}", "/v2/items/:id"])
def test_comment_preserves_common_route_references(route):
    from opswatch.review_comment import _clean

    assert _clean(f"Check {route}.") == f"Check {route}."
