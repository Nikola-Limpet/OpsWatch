"""Revocation cannot recall a GitHub request that has already been sent."""

import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from opswatch.account_reviews import ACCOUNT, AUTO_SINCE, enable_account
from opswatch.config import Config
from opswatch.review_worker import deliver_one
from opswatch.reviews import PullRequests
from opswatch.storage import Store

HEAD = "a" * 40
BASE = "b" * 40
ACTOR = {"id": 7, "login": "owner"}
LINK = "https://github.com/owner/web/pull/17#pullrequestreview-123"


@pytest.fixture
def jobs(tmp_path):
    config = Config(data_dir=str(tmp_path))
    with closing(Store(config.data_dir)) as store:
        store.set(ACCOUNT, {"account": "owner", "post_comments": True, "repositories": ["owner/web"]})
        store.set(AUTO_SINCE, 1)
        requests = PullRequests(config, store)
        reviews = [
            dict(role=role, verdict="pass", summary="Reviewed", findings=[]) for role in ("bugs", "quality")
        ]
        with store.db as db:
            db.execute(
                "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated,auto_since,"
                "expected_head,head_sha,base_sha,reviews,publish,comment_status) "
                "VALUES('web','owner/web','main',17,'passed',2,3,1,?,?,?,?,1,'pending')",
                (HEAD, HEAD, BASE, json.dumps(reviews)),
            )
        yield requests


@pytest.fixture
def post(jobs, monkeypatch):
    response = AsyncMock(return_value=ACTOR)

    async def github(env, path, payload=None):
        if path == "user":
            return ACTOR
        if "/reviews?" in path:
            return []
        if payload is None:
            return {
                "number": 17,
                "state": "open",
                "draft": False,
                "head": {"sha": HEAD},
                "base": {"ref": "main", "sha": BASE, "repo": {"full_name": "owner/web"}},
            }
        assert jobs.store.get(ACCOUNT)["post_comments"]
        await enable_account(jobs, "owner", False)
        return {"id": 123, "user": await response(), "state": "COMMENTED", **payload}

    monkeypatch.setattr("opswatch.review_comment._api", github)
    return response


def delivery(jobs):
    return jobs.db.execute("SELECT * FROM pr_reviews").fetchone()


async def test_verified_post_is_recorded_after_revocation_without_reauthorizing(jobs, post):
    await deliver_one(jobs)
    row = delivery(jobs)
    assert row["comment_status"] == "posted"
    assert row["comment_url"] == LINK
    assert row["publish"] == 0
    assert not jobs.store.get(ACCOUNT)["post_comments"]
    assert row["comment_attempts"] == 1
    await deliver_one(jobs)
    post.assert_awaited_once()


@pytest.mark.parametrize("failure", [TimeoutError(), {"id": 99}])
async def test_failed_or_unverified_post_stays_withdrawn(jobs, post, failure):
    post.side_effect = [failure]
    await deliver_one(jobs)
    row = delivery(jobs)
    assert row["comment_status"] == "skipped"
    assert row["comment_url"] is None
    assert row["publish"] == 0
    assert row["comment_retry_at"] == 0
    await deliver_one(jobs)
    post.assert_awaited_once()


@pytest.mark.parametrize("change", [{"number": 18}, {"head_sha": "c" * 40}, {"base_sha": "d" * 40}])
async def test_withdrawn_receipt_cannot_be_assigned_to_a_different_review(jobs, post, change):
    async def replace():
        with jobs.db as db:
            db.execute(
                "UPDATE pr_reviews SET number=:number,head_sha=:head_sha,base_sha=:base_sha",
                dict(delivery(jobs)) | change,
            )
        return ACTOR

    post.side_effect = replace
    await deliver_one(jobs)
    post.assert_awaited_once()
    row = delivery(jobs)
    assert row["comment_status"] == "skipped"
    assert row["comment_url"] is None
    assert row["publish"] == 0
