"""Nightly receives only the filtered prompt and returns validated reviewer reports."""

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

    async def desktop(argv, *, env, stdin, **kwargs):
        assert "GH_TOKEN" not in env
        if argv[1] == "--version":
            return "v1-nightly"
        if argv[2] == "list":
            assert argv[3:] == ["--project", "review-project", "--json"]
            return "[]"
        if failure == "offline":
            raise RuntimeError("private")
        if argv[2] == "show":
            return json.dumps(
                {
                    "thread": {
                        "threadId": argv[3],
                        "projectId": "wrong" if failure == "wrong project" else "review-project",
                        "runtimeMode": "full-access",
                        "providerInstanceId": "codex",
                        "model": "model",
                        "status": "completed",
                    }
                }
            )
        assert "cart.py" in stdin
        assert "cart.py" not in str(argv)
        if argv[2] == "start":
            title = argv[argv.index("--title") + 1]
            starts.append(title)
            identity = ("bugs" if title.startswith("Bug review") else "quality") + str(len(starts))
        else:
            assert argv[2] == "send"
            identity = argv[3]
            sends.append(identity)
        output = {"verdict": "pass", "summary": "OK", "findings": []}
        if identity.startswith("quality") and failure != "malformed report":
            output["security"] = dict.fromkeys(["access", "privacy", "delivery"], "unaffected")
        return json.dumps({"threadId": identity, "status": "completed", "output": output})

    monkeypatch.setattr(nightly_reviews, "run", desktop)
    for _ in range(2):
        results = await review_patch(Config(), "model", PATCH, {}, runner=runner, allow_partial=True)
        assert review_status(results) == ("blocked" if failure else "passed")
        assert "private" not in str(results)
    if not failure:
        assert len(set(starts)) == len(starts) == 4
        assert all("owner/cart PR #4" in title for title in starts)
        assert not sends
