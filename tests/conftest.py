from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def signature_response():
    def build(info, number, login="owner", user_id=123):
        account = {"login": login, "databaseId": user_id}
        nodes = [
            {
                "commit": {
                    "oid": c["oid"],
                    "signature": {
                        "state": "VALID",
                        "isValid": True,
                        "wasSignedByGitHub": False,
                        "signer": dict(account),
                    },
                }
            }
            for c in info["commits"]
        ]
        pr = {
            field: info[field]
            for field in ("baseRefName", "baseRefOid", "headRefOid", "state", "isCrossRepository")
        }
        pr.update(
            number=number,
            commits={"totalCount": len(nodes), "pageInfo": {"hasNextPage": False}, "nodes": nodes},
        )
        return {"data": {"viewer": account, "repository": {"nameWithOwner": "Owner/Web", "pullRequest": pr}}}

    return build


@pytest.fixture
def codex_login(monkeypatch):
    """Keep scripted worker tests independent of the operator's login and installed CLI."""
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    check = AsyncMock(return_value="")
    monkeypatch.setattr("opswatch.codex_runtime.run", check)
    return check


@pytest.fixture
def transient_writer():
    """Hold a real WAL writer longer than the worker's per-attempt timeout."""
    import asyncio
    import sqlite3

    connections = []

    def acquire(store):
        store.db.execute("PRAGMA busy_timeout=75")
        db = sqlite3.connect(store.directory / "opswatch.sqlite3")
        db.execute("BEGIN IMMEDIATE")
        timer = asyncio.get_running_loop().call_later(0.5, db.rollback)
        connections.append((timer, db))

    yield acquire
    for timer, db in connections:
        timer.cancel()
        db.close()
