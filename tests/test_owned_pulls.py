"""Account inventory must be complete before the worker can compare PR heads."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from opswatch.owned_pulls import Pull, inventory

OWNER = "Example"
SHOP = "Example/Shop"
CREATED = datetime(2026, 11, 28, tzinfo=UTC)
HEAD = "a" * 40
PRIVATE = "private GitHub data"


def pull(number=1, **fields):
    return {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "createdAt": CREATED.isoformat(),
        "headRefOid": HEAD,
        "baseRefName": "release/v2",
        **fields,
    }


def page(*nodes, cursor=None, count=None):
    return {
        "nodes": nodes,
        "totalCount": len(nodes) if count is None else count,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }


def repo(name=SHOP, **fields):
    return {
        "id": f"id-{name}",
        "nameWithOwner": name,
        "isDisabled": False,
        "isArchived": False,
        "pullRequests": page(),
        **fields,
    }


def response(repos=None, *, login=OWNER, node=None, **fields):
    return json.dumps({"data": {"viewer": {"login": login, "repositories": repos}, "node": node}, **fields})


@pytest.fixture
def github(monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr("opswatch.owned_pulls.run", run)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", PRIVATE)
    return run


async def test_batches_all_owned_repos_and_preserves_drafts_and_base_names(github):
    first = repo(pullRequests=page(pull(), pull(2, isDraft=True, baseRefName="trunk")))
    github.return_value = response(
        page(
            first,
            repo("Example/Fork"),
            repo("Example/Old", isArchived=True),
            repo("Example/Locked", isDisabled=True),
        )
    )
    login, repos = await inventory("example")
    assert login == OWNER
    assert repos == {
        SHOP: [
            Pull(1, CREATED.timestamp(), False, HEAD, "release/v2"),
            Pull(2, CREATED.timestamp(), True, HEAD, "trunk"),
        ],
        "Example/Fork": [],
    }
    github.assert_awaited_once()
    call = github.await_args
    assert call.args[0][:3] == ["gh", "api", "graphql"]
    query = next(arg for arg in call.args[0] if arg.startswith("query="))
    assert "affiliations: [OWNER]" in query
    assert "isFork" not in query
    assert "privacy:" not in query
    assert "states: [OPEN]" in query
    assert "baseRefName:" not in query
    assert "title" not in query
    assert "body" not in query
    assert "mutation" not in query
    assert "TELEGRAM_BOT_TOKEN" not in call.kwargs["env"]
    assert call.kwargs["env"]["GH_HOST"] == "github.com"


async def test_follows_repository_and_pull_cursors_independently(github, monkeypatch):
    monkeypatch.setattr("opswatch.owned_pulls.time_ns", iter([10, 20, 30]).__next__)
    first = repo(pullRequests=page(pull(), count=2, cursor="pull-page"))
    github.side_effect = [
        response(page(first, count=2, cursor="repo-page")),
        response(page(repo("Example/Mobile"), count=2)),
        response(node=repo(pullRequests=page(pull(2), count=2))),
    ]
    login, repos = await inventory()
    assert login == OWNER
    assert set(repos) == {SHOP, "Example/Mobile"}
    assert [item.number for item in repos[SHOP]] == [1, 2]
    assert [item.observed_ns for item in repos[SHOP]] == [10, 30]
    assert github.await_count == 3
    assert github.await_args_list[1].args[0][-2:] == ["-f", "after=repo-page"]
    assert github.await_args_list[2].args[0][-4:] == ["-f", f"id=id-{SHOP}", "-f", "pullAfter=pull-page"]


@pytest.mark.parametrize(
    "raw",
    [
        PRIVATE,
        response(),
        response(page(), errors=[{"message": PRIVATE}]),
        response(page(repo("Elsewhere/Shop"))),
        response(page(repo("Example/.."))),
        response(page(repo(), repo("Example/SHOP"))),
        response(page(repo(), repo("Example/Web", id=f"id-{SHOP}"))),
        response(page(repo(), count=2)),
        response(page(cursor="empty", count=3)),
        response(page(repo(pullRequests=page(pull(), pull())))),
        response(page(repo(pullRequests=page(pull(), count=2)))),
        response(page(repo(pullRequests=page(pull(state="CLOSED"))))),
        response(page(repo(pullRequests=page(pull(True))))),
        response(page(repo(pullRequests=page(pull(baseRefName=""))))),
        response(page(repo(pullRequests=page(pull(isDraft="no"))))),
        response(page(repo(pullRequests=page(pull(createdAt="2026-11-28T00:00:00"))))),
        response(page(repo(pullRequests=page(pull(headRefOid=PRIVATE))))),
        response(page(repo(pullRequests=page(pull(headRefOid="a" * 39))))),
    ],
)
async def test_reject_partial_or_invalid_inventory(github, raw):
    github.return_value = raw
    with pytest.raises(ValueError) as exc:
        await inventory()
    assert PRIVATE not in str(exc.value)


@pytest.mark.parametrize("error", [TimeoutError(PRIVATE), RuntimeError(PRIVATE), OSError(PRIVATE)])
async def test_cli_exceptions_do_not_disclose_data_or_return_partial_results(github, error):
    github.side_effect = [response(page(repo(), cursor="next", count=2)), error]
    with pytest.raises(ValueError) as exc:
        await inventory()
    assert PRIVATE not in str(exc.value)


async def test_account_is_checked_against_expected_login_and_on_every_page(github):
    github.return_value = response(page())
    with pytest.raises(ValueError):
        await inventory("Other")
    github.side_effect = [response(page(repo(), cursor="next", count=2)), response(page(), login="Other")]
    with pytest.raises(ValueError):
        await inventory()


async def test_repeated_cursor_cannot_loop(github):
    github.side_effect = [
        response(page(repo(), cursor="next", count=3)),
        response(page(repo("Example/Two"), cursor="next", count=3)),
    ]
    with pytest.raises(ValueError, match="pagination"):
        await inventory()


@pytest.mark.parametrize(
    "change",
    [{"nameWithOwner": "Other/Shop"}, {"id": "changed"}, {"isArchived": True}, {"isDisabled": True}],
)
async def test_repo_changes_during_overflow_read_reject_inventory(github, change):
    github.side_effect = [
        response(page(repo(pullRequests=page(pull(), cursor="next", count=2)))),
        response(node=repo(pullRequests=page(pull(2), count=2), **change)),
    ]
    with pytest.raises(ValueError, match="repository changed"):
        await inventory()


async def test_worker_shutdown_propagates_cancellation(github):
    github.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await inventory()
