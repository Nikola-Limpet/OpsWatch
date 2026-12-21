"""Nightly receives only the filtered prompt and returns validated reviewer reports."""

import asyncio
import json

import pytest

from opswatch import nightly_reviews
from opswatch.config import Config
from opswatch.reviewers import review_patch, review_status

PATCH = """diff --git a/cart.py b/cart.py
--- a/cart.py
+++ b/cart.py
@@ -1 +1 @@
-return 1
+return 2
"""


@pytest.mark.parametrize("failure", [None, "wrong project", "malformed report", "offline"])
async def test_desktop_roles_and_failure_handling(monkeypatch, failure):
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "review-project")
    monkeypatch.setenv("GH_TOKEN", "private")
    runner = nightly_reviews.review_runner(None, "owner/cart PR #4")
    starts, sends = [], []

    completed = {}

    async def desktop(argv, *, env, stdin, **kwargs):
        assert "GH_TOKEN" not in env
        if argv[1] == "--version":
            return "v1-nightly"
        if failure == "offline":
            raise RuntimeError("private")
        if argv[2] == "show":
            identity = argv[3]
            run_id, output = completed[identity]
            return json.dumps(
                {
                    "thread": {
                        "threadId": identity,
                        "projectId": "wrong" if failure == "wrong project" else "review-project",
                        "runtimeMode": "full-access",
                        "providerInstanceId": "codex",
                        "model": "model",
                        "status": "completed",
                        "latestRunId": run_id,
                        "activeRunId": None,
                    },
                    "messages": [{"role": "assistant", "runId": run_id, "text": json.dumps(output)}],
                    "error": None,
                }
            )
        assert "cart.py" in stdin
        assert "cart.py" not in str(argv)
        assert "--output-schema" not in argv
        assert argv[-3:] == ["--wait", "--json", "-"]
        if argv[2] == "start":
            title = argv[argv.index("--title") + 1]
            starts.append(title)
            identity = "bugs" if title.startswith("Bug review") else "quality"
        else:
            assert argv[2] == "send"
            identity = argv[3]
            sends.append(identity)
        assert stdin.startswith(f"OpsWatch {identity} review · owner/cart PR #4\n")
        schema = json.loads(next(line for line in stdin.splitlines() if line.startswith('{"$defs"')))
        assert ("security" in schema["required"]) == (identity == "quality")
        output = {"verdict": "pass", "summary": "OK", "findings": []}
        if identity == "quality" and failure != "malformed report":
            output["security"] = dict.fromkeys(["access", "privacy", "delivery"], "unaffected")
        completed[identity] = argv[2], output
        return json.dumps({"threadId": identity, "status": "completed", "runId": argv[2]})

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    for _ in range(2):
        results = await review_patch(Config(), "model", PATCH, {}, runner=runner, allow_partial=True)
        assert review_status(results) == ("blocked" if failure else "passed")
        assert "private" not in str(results)
    if not failure:
        assert len(set(starts)) == len(starts) == 2
        assert all("owner/cart PR #4" in title for title in starts)
        assert sorted(sends) == ["bugs", "quality"]


@pytest.mark.parametrize(
    "scenario",
    [
        "changed before send",
        "repeated receipt",
        "older receipt",
        "malformed reply",
        "lookup timeout",
        "changed after timeout",
    ],
)
async def test_reuse_checks_fresh_receipts_and_recovers_after_failed_lookup(monkeypatch, tmp_path, scenario):
    schema = tmp_path / "schema.json"
    schema.write_text("{}")
    thread = {
        "threadId": "bugs",
        "projectId": "project",
        "runtimeMode": "full-access",
        "providerInstanceId": "codex",
        "model": "model",
        "status": "completed",
    }
    calls = []

    async def desktop(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "show":
            run_id = thread["latestRunId"]
            if argv[argv.index("--messages") + 1] == "0":
                return json.dumps({"thread": thread})
            if scenario in ("lookup timeout", "changed after timeout") and len(calls) == 2:
                raise TimeoutError
            text = "{" if scenario == "malformed reply" and len(calls) == 2 else json.dumps({"run": run_id})
            message = {"role": "assistant", "runId": run_id, "text": text}
            return json.dumps({"thread": thread, "messages": [message]})
        calls.append(argv[2])
        if scenario == "older receipt" and len(calls) == 3:
            # Replay the first receipt while the desktop still shows the second run.
            return json.dumps({"status": "completed", "threadId": "bugs", "runId": "1"})
        run_id = "1" if scenario == "repeated receipt" else str(len(calls))
        thread["latestRunId"] = run_id
        return json.dumps({"status": "completed", "threadId": "bugs", "runId": run_id})

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    runner = nightly_reviews.NightlyReviews("project", "owner/cart PR #4")
    args = ("bugs", PATCH, schema, "model", Config())
    assert await runner.review(*args) == {"run": "1"}
    if scenario == "changed before send":
        thread["latestRunId"] = "unrelated"
        with pytest.raises(ValueError, match="run changed"):
            await runner.review(*args)
        assert calls == ["start"]
    elif scenario == "repeated receipt":
        with pytest.raises(ValueError, match="receipt"):
            await runner.review(*args)
        assert calls == ["start", "send"]
    elif scenario == "older receipt":
        assert await runner.review(*args) == {"run": "2"}
        with pytest.raises(ValueError, match="receipt"):
            await runner.review(*args)
        assert await runner.review(*args) == {"run": "4"}
        assert calls == ["start", "send", "send", "send"]
    else:
        if scenario == "malformed reply":
            with pytest.raises(ValueError, match="Invalid Nightly report JSON"):
                await runner.review(*args)
        else:
            with pytest.raises(TimeoutError):
                await runner.review(*args)
        if scenario == "changed after timeout":
            thread["latestRunId"] = "unrelated"
            with pytest.raises(ValueError, match="run changed"):
                await runner.review(*args)
            assert calls == ["start", "send"]
            return
        assert await runner.review(*args) == {"run": "3"}
        assert calls == ["start", "send", "send"]


async def test_concurrent_roles_cannot_claim_the_same_thread(monkeypatch, tmp_path):
    schema = tmp_path / "schema.json"
    schema.write_text("{}")
    starts = []
    thread = {
        "threadId": "shared",
        "projectId": "project",
        "runtimeMode": "full-access",
        "providerInstanceId": "codex",
        "model": "model",
        "status": "completed",
        "latestRunId": "same",
    }

    async def desktop(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "show":
            # Let both starts return before either state lookup finishes.
            await asyncio.sleep(0)
            assert len(starts) == 2
            message = {"role": "assistant", "runId": "same", "text": '{"verdict":"pass"}'}
            return json.dumps({"thread": thread, "messages": [message]})
        assert argv[2] == "start"
        starts.append(argv[argv.index("--title") + 1])
        return json.dumps({"status": "completed", "threadId": "shared", "runId": "same"})

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    runner = nightly_reviews.NightlyReviews("project", "owner/cart PR #4")
    results = await asyncio.gather(
        *(runner.review(role, PATCH, schema, "model", Config()) for role in ("bugs", "quality")),
        return_exceptions=True,
    )
    assert len(set(starts)) == 2
    assert results.count({"verdict": "pass"}) == 1
    assert sum(isinstance(r, ValueError) and "separate threads" in str(r) for r in results) == 1
    assert len(runner.threads) == 1


@pytest.mark.parametrize(
    "detail",
    [
        'Transport failed. Evidence: {"code":"invalid_prompt"}',
        "Connection lost\nInvalid prompt: private evidence",
        json.dumps({"error": {"message": "Transport failed: invalid prompt", "code": "network"}}),
        json.dumps({"error": "Connection lost", "evidence": {"code": "invalid_prompt"}}),
    ],
)
async def test_echoed_review_evidence_is_not_a_provider_rejection(monkeypatch, detail):
    async def desktop(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        raise RuntimeError(kwargs["failure_summary"](detail))

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    runner = nightly_reviews.NightlyReviews("review-project", "owner/cart PR #4")
    results = await review_patch(Config(), "model", PATCH, {}, runner=runner, allow_partial=True)
    assert review_status(results) == "blocked"
    for result in results:
        assert "could not run. Check T3 Code Nightly" in result["summary"]
        assert detail not in str(result)


@pytest.mark.parametrize(
    "diagnostic",
    [
        "Invalid prompt: private evidence",
        "Provider error: Invalid prompt: private evidence",
        json.dumps({"error": {"code": "invalid_prompt", "message": "private evidence"}}),
        json.dumps({"error": {"message": "Invalid prompt: private evidence"}}),
    ],
)
async def test_rejected_prompt_blocks_without_leaking_diagnostics(monkeypatch, diagnostic):
    async def desktop(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        raise RuntimeError(kwargs["failure_summary"](diagnostic))

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    runner = nightly_reviews.NightlyReviews("review-project", "owner/cart PR #4")
    results = await review_patch(Config(), "model", PATCH, {}, runner=runner, allow_partial=True)
    assert review_status(results) == "blocked"
    assert "provider rejected" in str(results)
    assert "private evidence" not in str(results)


@pytest.mark.parametrize(
    "failure",
    [
        "missing receipt",
        "interrupted",
        "provider error",
        "newer run",
        "running",
        "user message",
        "stale message",
        "missing message",
        "truncated",
        "duplicate verdict",
        "prose",
        "extra field",
        "oversized",
        "deeply nested",
    ],
)
async def test_use_only_the_verified_final_reply(monkeypatch, failure):
    """A pre-interruption tool receipt or an unrelated turn cannot authorize a pass."""
    good = {"verdict": "pass", "summary": "OK", "findings": []}
    receipt = {"status": "completed", "threadId": "bugs", "runId": "one", "output": good}
    thread = {
        "threadId": "bugs",
        "projectId": "project",
        "runtimeMode": "full-access",
        "providerInstanceId": "codex",
        "model": "model",
        "status": "completed",
        "latestRunId": "one",
        "activeRunId": None,
    }
    message = {"role": "assistant", "runId": "one", "text": json.dumps(good)}
    state = {"thread": thread, "messages": [message], "error": None}
    if failure == "missing receipt":
        del receipt["runId"]
    elif failure == "interrupted":
        thread["status"] = "failed"
    elif failure == "provider error":
        state["error"] = "Invalid prompt: private diagnostic"
    elif failure == "newer run":
        thread["latestRunId"] = "two"
    elif failure == "running":
        thread["activeRunId"] = "two"
    elif failure == "user message":
        message["role"] = "user"
    elif failure == "stale message":
        message["runId"] = "zero"
    elif failure == "missing message":
        state["messages"] = []
    elif failure == "truncated":
        message["text"] = message["text"][:-1]
    elif failure == "duplicate verdict":
        message["text"] = '{"verdict":"blocked",' + message["text"][1:]
    elif failure == "prose":
        message["text"] += "\nprivate diagnostic"
    elif failure == "extra field":
        message["text"] = json.dumps({**good, "unexpected": "private diagnostic"})
    elif failure == "oversized":
        message["text"] = json.dumps({**good, "summary": "x" * 70000})
    elif failure == "deeply nested":
        message["text"] = "[" * 2000 + "]" * 2000

    async def desktop(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "show":
            assert argv[argv.index("--messages") + 1] == "1"
            return json.dumps(state)
        return json.dumps(receipt)

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    runner = nightly_reviews.NightlyReviews("project", "owner/cart PR #4")
    results = await review_patch(Config(), "model", PATCH, {}, runner=runner, allow_partial=True)
    assert results[0]["role"] == "bugs"
    assert results[0]["verdict"] == "blocked"
    assert results[0]["findings"] == []
    assert "private diagnostic" not in str(results)
    assert review_status(results) == "blocked"


@pytest.mark.parametrize("phase", ["command", "receipt", "thread"])
async def test_provider_rejection_stops_large_reviews_without_retry(monkeypatch, phase):
    from opswatch import reviewers
    from opswatch.review_safety import ReviewInput

    def batches(patch, *, allow_partial):
        return ReviewInput((patch, patch), 2, 0, 0)

    monkeypatch.setattr(reviewers, "prepare_review", batches)
    starts = []
    error = {"code": "invalid_prompt", "message": "private diagnostic"}

    async def desktop(argv, **kwargs):
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "show":
            return json.dumps({"error": error, "thread": {"status": "failed"}})
        assert argv[2] == "start"
        starts.append(argv[argv.index("--title") + 1])
        if phase == "command":
            kwargs["failure_summary"](json.dumps(error))
        if phase == "receipt":
            return json.dumps({"status": "failed", "error": error})
        return json.dumps({"status": "completed", "threadId": f"test-{len(starts)}", "runId": "run"})

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    runner = nightly_reviews.NightlyReviews("project", "owner/cart PR #4")
    results = await review_patch(Config(), "model", PATCH, {}, runner=runner, allow_partial=True)
    assert len(starts) == len(set(starts)) == 2
    assert review_status(results) == "blocked"
    assert "private diagnostic" not in str(results)
    for result in results:
        assert "provider rejected" in result["summary"]
        assert result["review_progress"]["completed"] == 0
        assert not result["findings"]
