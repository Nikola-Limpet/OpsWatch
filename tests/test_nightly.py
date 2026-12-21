"""Exercise desktop routing without a running Nightly or a real provider."""

import json
from pathlib import Path

import pytest
from test_repair_corrections import Flow

from opswatch import nightly
from opswatch.nightly_links import attach_threads


async def test_nightly_correction_stays_in_one_worktree_and_thread(tmp_path, monkeypatch, codex_login):
    monkeypatch.setenv("OPSWATCH_CODING_BACKEND", "t3-nightly")
    flow = Flow(tmp_path, monkeypatch)
    flow.checks("from app import value; assert value == 3")
    flow.verdicts = [("pass", [])]
    actions = []
    identity = "mcp:22222222-2222-2222-2222-222222222222"
    destination = "11111111-1111-1111-1111-111111111111/" + identity.replace(":", "%3A")
    row = {
        "threadId": identity,
        "runtimeMode": "full-access",
        "providerInstanceId": "codex",
        "link": f"https://app.t3.codes/threads/{destination}",
    }
    tree = None

    async def desktop(argv, *, env, stdin, timeout):
        nonlocal tree
        assert "CODEX_API_KEY" not in env and "GH_TOKEN" not in env
        if argv[1] == "--version":
            return "t3 v0.1-nightly"
        if argv[1:3] == ["project", "add"]:
            tree = Path(argv[3])
            return "Added project test-project (OpsWatch)"
        if argv[2] == "list":
            assert argv[4] == str(tree)
            return json.dumps([row])
        actions.append(argv[2])
        assert "--wait" in argv and "--output-schema" in argv and argv[-1] == "-"
        assert "owner/web" in stdin and "owner/web" not in argv
        if argv[2] == "start":
            assert argv[3] == "test-project"
            assert "OW-0001" in argv[argv.index("--title") + 1]
            row["model"] = argv[argv.index("--model") + 1]
            (tree / "app.py").write_text("value = 2\n")
        else:
            assert argv[3] == identity and "failed_check" in stdin
            (tree / "app.py").write_text("value = 3\n")
        return json.dumps(
            {"threadId": identity, "status": "completed", "output": {"outcome": "fixed", "summary": "fixed"}}
        )

    monkeypatch.setattr(nightly, "run", desktop)
    try:
        result = await flow.execute()
        assert result["status"] == "pr_open", result
        assert result["t3_thread_id"] == identity
        view = {"id": result["id"]}
        attach_threads(flow.store.db, [view], [])
        assert view["nightly_threads"] == {"coding": destination}
        assert actions == ["start", "send"]
        assert len(flow.reviewed) == 1
    finally:
        flow.store.close()


def test_pr_title_and_selection(monkeypatch):
    monkeypatch.delenv("OPSWATCH_CODING_BACKEND", raising=False)
    assert not nightly.use_nightly()
    assert (
        nightly.thread_title({"number": 72, "id": "FX-0001"}, "org/app")
        == "OpsWatch · org/app · Fix PR #72 · FX-0001"
    )
    monkeypatch.setenv("OPSWATCH_CODING_BACKEND", "other")
    with pytest.raises(ValueError):
        nightly.use_nightly()
