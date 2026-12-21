"""Fetch only the metadata needed to discover new GitHub pull requests."""

from __future__ import annotations

import re
from time import time_ns
from typing import Literal

from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from .config import RepairRepository
from .process import run
from .repairs import _github_environment, repair_environment

_QUERY = """
query($owner: String!, $name: String!, $base: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequests(first: 100, after: $after, states: [OPEN], baseRefName: $base,
                 orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { number createdAt isDraft state baseRefName }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def github_account(user) -> tuple[str, int] | None:
    """Require the GitHub account that authenticated the local CLI."""
    login, number = (user.get("login"), user.get("id")) if isinstance(user, dict) else (None, None)
    if type(number) is not int or number <= 0 or not isinstance(login, str):
        return None
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
        return None
    return login, number


def authored_by(info: dict, login: str) -> bool:
    """Require affirmative author evidence for the PR and every commit, including the tip."""

    def matches(author):
        return (
            isinstance(author, dict)
            and isinstance(author.get("login"), str)
            and author["login"].isascii()
            and author.get("is_bot", False) is False
            and author["login"].lower() == login.lower()
        )

    commits = info.get("commits")
    # gh lists at most 100 commits. A longer list may hide another author.
    if not matches(info.get("author")) or not isinstance(commits, list) or not 0 < len(commits) < 100:
        return False
    verified = set()
    for commit in commits:
        if not isinstance(commit, dict):
            return False
        oid, authors = commit.get("oid"), commit.get("authors")
        if not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid) or oid in verified:
            return False
        if not isinstance(authors, list) or not authors or not all(map(matches, authors)):
            return False
        verified.add(oid)
    head = info.get("headRefOid")
    return isinstance(head, str) and head in verified


_SIGNATURE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  viewer { login databaseId }
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequest(number: $number) {
      number state isCrossRepository baseRefName baseRefOid headRefOid
      commits(first: 100) {
        totalCount pageInfo { hasNextPage }
        nodes { commit { oid signature { isValid state wasSignedByGitHub signer { login databaseId } } } }
      }
    }
  }
}
"""


class _Signer(BaseModel):
    login: str = Field(pattern=r"^[A-Za-z0-9-]{1,39}$")
    databaseId: int = Field(gt=0)

    def matches(self, viewer: tuple[str, int]) -> bool:
        return self.login.lower() == viewer[0].lower() and self.databaseId == viewer[1]


class _Signature(BaseModel):
    isValid: bool
    state: Literal["VALID"]
    wasSignedByGitHub: bool
    signer: _Signer


class _SignedCommit(BaseModel):
    oid: str = Field(validation_alias=AliasPath("commit", "oid"))
    signature: _Signature = Field(validation_alias=AliasPath("commit", "signature"))


class _SignedPull(BaseModel):
    number: int
    state: Literal["OPEN"]
    isCrossRepository: bool
    baseRefName: str
    baseRefOid: str = Field(pattern="^[a-f0-9]{40}$")
    headRefOid: str
    count: int = Field(validation_alias=AliasPath("commits", "totalCount"))
    more: bool = Field(validation_alias=AliasPath("commits", "pageInfo", "hasNextPage"))
    commits: list[_SignedCommit] = Field(validation_alias=AliasPath("commits", "nodes"), max_length=99)


class _Signatures(BaseModel):
    errors: list | None = None
    viewer: _Signer = Field(validation_alias=AliasPath("data", "viewer"))
    name: str = Field(validation_alias=AliasPath("data", "repository", "nameWithOwner"))
    pull: _SignedPull = Field(validation_alias=AliasPath("data", "repository", "pullRequest"))


async def require_signatures(github: str, number: int, info: dict, viewer: tuple[str, int], fetch) -> None:
    """Bind GitHub's signature evidence to the account and the complete, already attributed revision."""
    owner, name = github.split("/")
    args = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_SIGNATURE_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"number={number}",
    ]
    try:
        raw = await fetch(args)
    except (RuntimeError, OSError, ValueError):
        raise RuntimeError("Could not read commit signatures from GitHub. Check access and retry.") from None
    message = "Every PR commit must have a verified personal signature from the signed-in GitHub account."
    try:
        response = _Signatures.model_validate_json(raw, strict=True)
    except ValidationError:
        # Neither the signing identity nor GraphQL diagnostics belong in a saved error.
        raise ValueError(message) from None
    pr = response.pull
    if (
        response.errors
        or not response.viewer.matches(viewer)
        or not authored_by(info, viewer[0])
        or response.name.lower() != github.lower()
        or pr.number != number
        or pr.isCrossRepository
        or pr.baseRefName != info.get("baseRefName")
        or pr.baseRefOid != info.get("baseRefOid")
        or pr.headRefOid != info.get("headRefOid")
        or pr.more
        or pr.count != len(pr.commits)
        or pr.count != len(info["commits"])
        or {c.oid for c in pr.commits} != {c["oid"] for c in info["commits"]}
        or any(
            not c.signature.isValid or c.signature.wasSignedByGitHub or not c.signature.signer.matches(viewer)
            for c in pr.commits
        )
    ):
        raise ValueError(message)


class _Pull(BaseModel):
    number: int = Field(ge=1, le=999_999_999)
    created: AwareDatetime = Field(alias="createdAt")
    draft: bool = Field(alias="isDraft")
    state: Literal["OPEN"]
    base: str = Field(alias="baseRefName")


class _Page(BaseModel):
    nodes: list[_Pull]
    has_next: bool = Field(validation_alias=AliasPath("pageInfo", "hasNextPage"))
    cursor: str | None = Field(validation_alias=AliasPath("pageInfo", "endCursor"))


class _Response(BaseModel):
    errors: list | None = None
    name: str = Field(validation_alias=AliasPath("data", "repository", "nameWithOwner"))
    page: _Page = Field(validation_alias=AliasPath("data", "repository", "pullRequests"))


def _parse_page(raw: str, repo: RepairRepository) -> _Page:
    try:
        response = _Response.model_validate_json(raw, strict=True)
    except ValidationError:
        # Validation errors can contain private GitHub response data.
        raise ValueError("Invalid GitHub pull request page") from None
    if response.errors or response.name.casefold() != repo.github.casefold():
        raise ValueError("Could not verify the GitHub repository")
    if any(pull.base != repo.base for pull in response.page.nodes):
        raise ValueError("Unexpected pull request base branch")
    return response.page


async def open_pulls(repo: RepairRepository, since: float) -> list[tuple[float, int, int]]:
    """List ready PRs newest first, including PRs created exactly at the cutoff."""
    owner, name = repo.github.split("/")
    args = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-f",
        f"base={repo.base}",
    ]
    env = _github_environment(repair_environment())
    cursors = set()
    found = {}
    after = []
    while True:
        observed_ns = time_ns()
        raw = await run([*args, *after], env=env, timeout=30)
        page = _parse_page(raw, repo)
        for pull in page.nodes:
            created = pull.created.timestamp()
            if created < since:
                return list(found.values())
            if not pull.draft:
                found[pull.number] = (created, pull.number, observed_ns)
        if not page.has_next:
            return list(found.values())
        if not page.nodes or not page.cursor or page.cursor in cursors:
            raise ValueError("Invalid GitHub pagination cursor")
        cursors.add(page.cursor)
        after = ["-f", f"after={page.cursor}"]
