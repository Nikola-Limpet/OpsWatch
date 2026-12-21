"""Offline tests for read-only, paginated GitHub pull request discovery."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from opswatch.config import RepairRepository
from opswatch.github_pulls import open_pulls, require_signatures

REPO = RepairRepository(id="shop", github="Owner/Shop", base="release/next", checks=[["test"]])
SINCE = datetime(2026, 12, 1, tzinfo=UTC).timestamp()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "partial",
        "viewer",
        "viewer_id",
        "repo",
        "number",
        "base",
        "branch",
        "head",
        "fork",
        "closed",
        "count",
        "cursor",
        "missing",
        "duplicate",
        "unrelated",
        "unsigned",
        "signer",
        "signer_id",
        "proxy",
        "state",
        "truthy",
        "invalid",
        "omitted",
        "unavailable",
        "bad_json",
    ],
)
async def test_signatures_require_exact_revision_and_personal_signer(signature_response, invalid):
    info = dict(
        baseRefName="main",
        baseRefOid="a" * 40,
        headRefOid="c" * 40,
        state="OPEN",
        isCrossRepository=False,
        author={"login": "Owner"},
        commits=[{"oid": x * 40, "authors": [{"login": "OWNER"}]} for x in "bc"],
    )
    response = signature_response(info, 17)
    data = response["data"]
    repo = data["repository"]
    pr = repo["pullRequest"]
    commits = pr["commits"]
    nodes = commits["nodes"]
    first = nodes[0]["commit"]
    sig = first["signature"]
    mutations = {
        "partial": (response, "errors", [{"message": "private-marker"}]),
        "viewer": (data["viewer"], "login", "other"),
        "viewer_id": (data["viewer"], "databaseId", True),
        "repo": (repo, "nameWithOwner", "other/web"),
        "number": (pr, "number", 18),
        "base": (pr, "baseRefOid", "f" * 40),
        "branch": (pr, "baseRefName", "release"),
        "head": (pr, "headRefOid", "e" * 40),
        "fork": (pr, "isCrossRepository", True),
        "closed": (pr, "state", "CLOSED"),
        "count": (commits, "totalCount", 3),
        "cursor": (commits["pageInfo"], "hasNextPage", True),
        "missing": (commits, "nodes", nodes[1:]),
        "duplicate": (first, "oid", info["headRefOid"]),
        "unrelated": (first, "oid", "d" * 40),
        "unsigned": (first, "signature", None),
        "signer": (sig["signer"], "login", "private-marker"),
        "signer_id": (sig["signer"], "databaseId", 456),
        "proxy": (sig, "wasSignedByGitHub", True),
        "state": (sig, "state", "UNKNOWN_KEY"),
        "truthy": (sig, "isValid", "true"),
        "invalid": (sig, "isValid", False),
    }
    if invalid in mutations:
        target, key, value = mutations[invalid]
        target[key] = value
    if invalid == "omitted":
        del first["signature"]
    fetch = AsyncMock(return_value="private-marker" if invalid == "bad_json" else json.dumps(response))
    if invalid == "unavailable":
        fetch.side_effect = RuntimeError("private-marker")
    check = require_signatures("owner/web", 17, info, ("Owner", 123), fetch)
    if invalid:
        with pytest.raises((ValueError, RuntimeError), match="signature") as exc:
            await check
        assert "private-marker" not in str(exc.value)
    else:
        await check
    args = fetch.await_args.args[0]
    assert args[:3] == ["gh", "api", "graphql"]
    assert args[-6:] == ["-f", "owner=owner", "-f", "name=web", "-F", "number=17"]
    assert "wasSignedByGitHub" in args[4]
    assert "signer { login databaseId }" in args[4]


def pull(number, offset=0, **fields):
    return {
        "number": number,
        "createdAt": datetime.fromtimestamp(SINCE + offset, UTC).isoformat().replace("+00:00", "Z"),
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": REPO.base,
        **fields,
    }


def page(*nodes, cursor=None, name="owner/shop", **fields):
    return json.dumps(
        {
            "data": {
                "repository": {
                    "nameWithOwner": name,
                    "pullRequests": {
                        "nodes": nodes,
                        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
                    },
                }
            },
            **fields,
        }
    )


@pytest.fixture
def github(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr("opswatch.github_pulls.run", client)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unused")
    return client


async def test_metadata_query_follows_cursors_and_stops_at_creation_cutoff(github, monkeypatch):
    monkeypatch.setattr("opswatch.github_pulls.time_ns", iter([10, 20]).__next__)
    github.side_effect = [
        page(pull(12, 300), pull(11, 200, isDraft=True), pull(10, 100), cursor="page-two"),
        page(pull(10, 100), pull(9), pull(8, -1), cursor="older"),
    ]
    assert await open_pulls(REPO, SINCE) == [(SINCE + 300, 12, 10), (SINCE + 100, 10, 20), (SINCE, 9, 20)]
    first, second = github.await_args_list
    argv = first.args[0]
    assert argv[:3] == ["gh", "api", "graphql"]
    assert {"owner=Owner", "name=Shop", f"base={REPO.base}"}.issubset(argv)
    query = next(arg for arg in argv if arg.startswith("query="))
    assert "orderBy: {field: CREATED_AT, direction: DESC}" in query
    assert "baseRefName: $base" in query
    assert "nodes { number createdAt isDraft state baseRefName }" in query
    assert second.args[0] == [*argv, "-f", "after=page-two"]
    assert first.kwargs["env"]["GH_HOST"] == "github.com"
    assert "TELEGRAM_BOT_TOKEN" not in first.kwargs["env"]
    assert first.kwargs["timeout"] > 0


async def test_draft_can_become_eligible_on_a_later_scan(github, monkeypatch):
    monkeypatch.setattr("opswatch.github_pulls.time_ns", lambda: 10)
    github.side_effect = [page(pull(3, isDraft=True)), page(pull(3)), page()]
    assert await open_pulls(REPO, SINCE) == []
    assert await open_pulls(REPO, SINCE) == [(SINCE, 3, 10)]
    assert await open_pulls(REPO, SINCE) == []


@pytest.mark.parametrize(
    "response",
    [
        "private details",
        '{"data":{"repository":null}}',
        page(pull(2), errors=[{"message": "private details"}]),
        page(name="other/shop"),
        page(pull(3, baseRefName="other")),
        page(pull(4, state="CLOSED")),
        page(pull(5, createdAt="private details")),
        page(pull(6, createdAt="2026-12-01T00:00:00")),
        page(pull(7, isDraft="false")),
        page(pull(True)),
        page(pull(0)),
        page(pull(1_000_000_000)),
        page(cursor="empty"),
    ],
)
async def test_incomplete_or_untrusted_page_never_returns_candidates(github, response):
    github.return_value = response
    with pytest.raises(ValueError) as caught:
        await open_pulls(REPO, SINCE)
    assert "private details" not in str(caught.value)


async def test_repeated_cursor_fails_without_returning_partial_results(github):
    github.side_effect = [page(pull(3), cursor="a"), page(pull(2), cursor="b"), page(pull(1), cursor="a")]
    with pytest.raises(ValueError, match="cursor"):
        await open_pulls(REPO, SINCE)


async def test_network_error_on_later_page_propagates_for_retry(github):
    github.side_effect = [page(pull(1), cursor="more"), TimeoutError()]
    with pytest.raises(TimeoutError):
        await open_pulls(REPO, SINCE)
