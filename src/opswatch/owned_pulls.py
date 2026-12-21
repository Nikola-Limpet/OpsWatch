"""Inventory the signed-in user's own repositories and open PR heads, including drafts."""

from __future__ import annotations

from dataclasses import dataclass, field
from time import time_ns
from typing import Literal

from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from .process import run
from .repairs import _github_environment, repair_environment

# Batch the first PR page with each repository. Only busy repositories need
# another call, addressed by immutable ID in case of a rename or transfer.
_REPO = """
fragment Repo on Repository {
  id nameWithOwner isArchived isDisabled
  pullRequests(first: 50, after: $pullAfter, states: [OPEN],
               orderBy: {field: CREATED_AT, direction: ASC}) {
    totalCount pageInfo { hasNextPage endCursor }
    nodes { number createdAt isDraft state headRefOid baseRefName }
  }
}
"""
_LIST = (
    """
query($after: String, $pullAfter: String) {
  viewer {
    login
    repositories(first: 100, after: $after, affiliations: [OWNER], isArchived: false,
                 orderBy: {field: CREATED_AT, direction: ASC}) {
      totalCount pageInfo { hasNextPage endCursor }
      nodes { ...Repo }
    }
  }
}
"""
    + _REPO
)
_MORE = (
    """
query($id: ID!, $pullAfter: String!) {
  viewer { login }
  node(id: $id) { ...Repo }
}
"""
    + _REPO
)


@dataclass(frozen=True)
class Pull:
    number: int
    created: float
    draft: bool
    head: str
    base: str
    observed_ns: int = field(default=0, compare=False)


class _Head(BaseModel):
    observed_ns: int = 0
    number: int = Field(ge=1, le=999_999_999)
    created: AwareDatetime = Field(alias="createdAt")
    draft: bool = Field(alias="isDraft")
    head: str = Field(alias="headRefOid", pattern=r"^[a-f0-9]{40}$")
    base: str = Field(alias="baseRefName", min_length=1, pattern=r"^[^\s\x00-\x1f\x7f]+$")
    state: Literal["OPEN"]


class _Page[T](BaseModel):
    nodes: list[T]
    count: int = Field(alias="totalCount", ge=0)
    more: bool = Field(validation_alias=AliasPath("pageInfo", "hasNextPage"))
    cursor: str | None = Field(validation_alias=AliasPath("pageInfo", "endCursor"))


class _Repository(BaseModel):
    id: str = Field(min_length=1)
    github: str = Field(alias="nameWithOwner", pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$")
    archived: bool = Field(alias="isArchived")
    disabled: bool = Field(alias="isDisabled")
    pulls: _Page[_Head] = Field(alias="pullRequests")


class _Response(BaseModel):
    errors: list | None = None
    login: str = Field(validation_alias=AliasPath("data", "viewer", "login"), pattern=r"^[A-Za-z0-9_-]+$")
    repos: _Page[_Repository] | None = Field(
        default=None, validation_alias=AliasPath("data", "viewer", "repositories")
    )
    repo: _Repository | None = Field(default=None, validation_alias=AliasPath("data", "node"))


async def _query(query, login, **variables):
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        args.extend(["-f", f"{key}={value}"])
    try:
        observed_ns = time_ns()
        raw = await run(args, env=_github_environment(repair_environment()), timeout=30)
        response = _Response.model_validate_json(raw, strict=True)
    except (ValidationError, OSError, RuntimeError):
        # The CLI and parser can include private GitHub data in their diagnostics.
        raise ValueError("Could not read GitHub account inventory") from None
    if response.errors or (login is not None and response.login.casefold() != login.casefold()):
        raise ValueError("Could not verify GitHub account inventory")
    repos = response.repos.nodes if response.repos else []
    for repo in [*repos, response.repo]:
        if repo:
            for head in repo.pulls.nodes:
                head.observed_ns = observed_ns
    return response


async def _collect(page, fetch):
    if page is None:
        raise ValueError("Missing GitHub inventory page")
    count = page.count
    nodes = list(page.nodes)
    cursors = set()
    while page.more:
        if not page.nodes or not page.cursor or page.cursor in cursors or len(nodes) >= count:
            raise ValueError("Invalid GitHub inventory pagination")
        cursors.add(page.cursor)
        page = await fetch(page.cursor)
        if page is None or page.count != count:
            raise ValueError("GitHub inventory changed during pagination")
        nodes.extend(page.nodes)
    if len(nodes) != count:
        raise ValueError("Incomplete GitHub inventory")
    return nodes


async def _pulls(repo, login):
    async def more(cursor):
        page = (await _query(_MORE, login, id=repo.id, pullAfter=cursor)).repo
        if not page or page.id != repo.id or page.github != repo.github or page.archived or page.disabled:
            raise ValueError("GitHub repository changed during pagination")
        return page.pulls

    heads = await _collect(repo.pulls, more)
    if len({pr.number for pr in heads}) != len(heads):
        raise ValueError("Duplicate GitHub pull request in inventory")
    return [
        Pull(pr.number, pr.created.timestamp(), pr.draft, pr.head, pr.base, pr.observed_ns) for pr in heads
    ]


async def inventory(expected_login: str | None = None) -> tuple[str, dict[str, list[Pull]]]:
    """Return only complete inventories. A failed scan must not replace the saved baseline."""
    first = await _query(_LIST, expected_login)
    login = first.login

    async def more(cursor):
        return (await _query(_LIST, login, after=cursor)).repos

    repos = await _collect(first.repos, more)
    if len({r.id for r in repos}) != len(repos) or len({r.github.casefold() for r in repos}) != len(repos):
        raise ValueError("Duplicate GitHub repository in inventory")
    result = {}
    for repo in repos:
        owner, name = repo.github.split("/")
        if owner.casefold() != login.casefold() or name in {".", ".."}:
            raise ValueError("Could not confirm GitHub repository ownership")
        if not repo.archived and not repo.disabled:
            result[repo.github] = await _pulls(repo, login)
    return login, result
