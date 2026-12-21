"""Thread destinations are controller metadata, never supplied by review content."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx

from opswatch import nightly_links
from opswatch.config import Config
from opswatch.dashboard import application, snapshot
from opswatch.nightly_links import ThreadLinks, attach_threads, watch_start
from opswatch.reviews import PullRequests
from opswatch.storage import Store

ENV = "11111111-1111-1111-1111-111111111111"
IDENTITY = "22222222-2222-2222-2222-222222222222"
PATH = f"{ENV}/mcp%3A{IDENTITY}"
ROW = {
    "link": f"https://app.t3.codes/threads/{PATH}",
    "threadId": f"mcp:{IDENTITY}",
    "projectId": "project",
    "model": "model",
    "runtimeMode": "full-access",
    "providerInstanceId": "codex",
    "createdBy": "agent",
    "title": "Bug review · owner/cart PR #1 · PR-0001",
}


async def test_live_thread_is_visible_in_local_api_before_review_finishes(tmp_path, monkeypatch):
    config = Config(
        data_dir=str(tmp_path),
        repair={
            "enabled": True,
            "repositories": [{"id": "cart", "github": "owner/cart", "checks": [["true"]]}],
        },
        targets=[
            {
                "id": "cart",
                "kind": "http",
                "name": "Cart",
                "url": "https://example.org",
                "repair_repo": "cart",
            }
        ],
    )
    with closing(Store(config.data_dir)) as store:
        queue = PullRequests(config, store)
        job = queue.enqueue("cart", 1)
        queue.claim()
        links = ThreadLinks(store, job["id"])
        current = {**ROW, "createdAt": datetime.now(UTC).isoformat()}
        old = {**current, "createdAt": "2020-01-01T00:00:00Z"}
        wrong = {**current, "projectId": "other"}
        started = asyncio.Event()

        async def command(*args):
            started.set()
            return json.dumps([old, wrong, current])

        monkeypatch.setattr(nightly_links.asyncio, "sleep", AsyncMock())
        async with watch_start(
            links, command, ["start", "project", "--title", ROW["title"]], "bugs", "model"
        ):
            await asyncio.wait_for(started.wait(), timeout=2)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
            ) as client:
                response = await client.get("/api/snapshot")
            review = response.json()["pr_reviews"][0]
            assert review["status"] == "reviewing"
            assert review["nightly_threads"] == {"bugs": PATH}
        assert "nightly_threads" not in snapshot(config)["pr_reviews"][0]
        assert "app.t3.codes" not in response.text


async def test_job_role_and_round_survive_restart_without_mixing_fix_and_review(tmp_path):
    with closing(Store(tmp_path)) as store:
        await ThreadLinks(store, "FX-0001").record("coding", ROW)
        await ThreadLinks(store, "RF-0001").record("quality", ROW)
        await ThreadLinks(store, "RF-0001", 2).record("bugs", ROW)
        await ThreadLinks(store, "PR-0001").record("quality", ROW)
        await ThreadLinks(store, "PR-0002").record("quality", ROW)
    with closing(Store(tmp_path)) as store:
        repairs = [{"id": "RF-0001"}]
        reviews = [{"id": "PR-0001", "fix": {"job": {"id": "FX-0001"}}}, {"id": "PR-0003"}]
        attach_threads(store.db, repairs, reviews)
        assert repairs[0]["nightly_threads"] == {"quality": PATH, "bugs2": PATH}
        assert reviews[0]["nightly_threads"] == {"quality": PATH}
        assert reviews[0]["fix"]["job"]["nightly_threads"] == {"coding": PATH}
        assert "nightly_threads" not in reviews[1]


async def test_ignore_malformed_destinations_and_corrupt_metadata(tmp_path):
    with closing(Store(tmp_path)) as store:
        links = ThreadLinks(store, "RF-0001")
        for url in ("https://other/threads/" + PATH, ROW["link"] + "?prompt=bad", ROW["link"] + "/../"):
            await links.record("coding", {**ROW, "link": url})
        await links.record("coding", {**ROW, "threadId": "mcp:" + ENV})
        assert store.get(links.key) is None
        store.set(links.key, {"coding": PATH + "#fragment", "private": PATH, "quality": ["bad"]})
        store.db.execute("INSERT INTO state VALUES ('nightly_threads:PR-0001','broken')")
        repair, review = {"id": "RF-0001"}, {"id": "PR-0001"}
        attach_threads(store.db, [repair], [review])
        assert "nightly_threads" not in repair
        assert "nightly_threads" not in review


async def test_rapid_review_completion_records_verified_thread_even_without_discovery(tmp_path, monkeypatch):
    from opswatch import nightly_reviews

    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "project")
    with closing(Store(tmp_path)) as store:
        runner = nightly_reviews.review_runner(
            None, "owner/cart PR #1 · PR-0001", ThreadLinks(store, "PR-0001")
        )
        (tmp_path / "schema.json").write_text("{}")
        cli = AsyncMock(
            side_effect=[
                "v1-nightly",
                "[]",
                json.dumps({"threadId": ROW["threadId"], "status": "completed", "runId": "run-1"}),
                json.dumps(
                    {
                        "thread": {**ROW, "status": "completed", "latestRunId": "run-1"},
                        "messages": [{"role": "assistant", "runId": "run-1", "text": '{"verdict":"pass"}'}],
                    }
                ),
            ]
        )
        monkeypatch.setattr(nightly_reviews, "run", cli)
        await runner.review("bugs", "test", tmp_path / "schema.json", "model", Config())
        assert store.get("nightly_threads:PR-0001") == {"bugs": PATH}
        assert cli.await_count == 4


async def test_ambiguous_active_threads_do_not_produce_a_guess(tmp_path, monkeypatch):
    monkeypatch.setattr(nightly_links.asyncio, "sleep", AsyncMock())
    current = {**ROW, "createdAt": datetime.now(UTC).isoformat()}
    command = AsyncMock(return_value=json.dumps([current, current]))
    with closing(Store(tmp_path)) as store:
        links = ThreadLinks(store, "PR-0001")
        await links.discover(command, "project", ROW["title"], "bugs", "model")
        assert store.get(links.key) is None


async def test_busy_link_save_keeps_both_roles(tmp_path, transient_writer):
    with closing(Store(tmp_path)) as store:
        links = ThreadLinks(store, "PR-0001")
        transient_writer(store)
        await asyncio.gather(links.record("bugs", ROW), links.record("quality", ROW))
        assert store.get(links.key) == {"bugs": PATH, "quality": PATH}
