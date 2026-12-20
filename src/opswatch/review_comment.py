"""Publish the two independent PR verdicts as one commit-pinned GitHub comment."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable

from pydantic import ValidationError

from .process import run
from .repairs import _github_environment, repair_environment
from .review_safety import safe_report_text
from .reviewers import CombinedReview, Review, completed_progress

_LABELS = {"bugs": "Bug review", "quality": "Code quality"}
_PAGE_SIZE = 100
_MAX_HISTORY_PAGES = 10
_HISTORY_TIMEOUT = 20
_SENSITIVE = re.compile(
    r"(?i)\b(?:gh[oprsu]_|github_pat_|sk-)[\w-]+|\b[a-z][a-z0-9+.-]{0,31}://\S+|"
    r"(?<![\w./])(?:[A-Z]:[\\/]|[~.]?/|\\\\)\S+"
)


class StaleReview(ValueError):
    """The reviewed commit is no longer publishable to the selected account."""


def _line(text: str) -> str:
    # Treat model text as data. Keep it on one line inside a literal span so it
    # cannot emit Markdown, HTML, bot commands, or a second delivery marker.
    clean = _SENSITIVE.sub("[redacted]", safe_report_text(text, 700))
    plain = " ".join(clean.split()).replace("`", "'").replace("@", "[at]").replace("<!--", "[comment]")
    # Escaping can expand model output. Keep the combined comment bounded even
    # when each reviewer has twenty long, multibyte findings.
    printable = "".join(c for c in plain if c.isprintable())
    if len(printable.encode()) > 1400:
        printable = printable.encode()[:1397].decode(errors="ignore") + "…"
    return "`" + printable + "`"


def _count(value, noun):
    return f"{value} {noun}" if value == 1 else f"{value} {noun}s"


def _marker(head: str, base_sha: str) -> str:
    return f"<!-- opswatch:pr-review:{head}:{base_sha} -->"


def _checked_review(record: dict) -> Review:
    try:
        schema = CombinedReview if record.get("review_progress", {}).get("batches", 1) > 1 else Review
        result = schema.model_validate({key: record.get(key) for key in Review.model_fields})
    except ValidationError:
        raise ValueError("Incomplete review results") from None
    if result.verdict == "blocked":
        raise ValueError("Blocked reviews stay local")
    return result


def _body(head: str, reviews: list[dict], *, base_sha: str) -> str:
    by_role = {r["role"]: r for r in reviews if isinstance(r, dict) and isinstance(r.get("role"), str)}
    if len(reviews) != len(_LABELS) or by_role.keys() != _LABELS.keys():
        raise ValueError("Both agent verdicts are required")
    coverage = [record.get("coverage_limited", False) for record in reviews]
    if not all(isinstance(flag, bool) for flag in coverage) or coverage[0] != coverage[1]:
        raise ValueError("Both reviewers must agree on review coverage")
    limited = coverage[0]
    progress = completed_progress(reviews)
    lines = [f"## OpsWatch review · `{head[:12]}`"]
    if progress:
        lines.extend(
            (
                "",
                (
                    f"Both reviewers completed all {progress['batches']} batches. "
                    if progress["batches"] > 1
                    else ""
                )
                + f"{_count(progress['files'], 'file')} changed · "
                f"{_count(progress['omitted_files'], 'file')} excluded · "
                f"{_count(progress['masked_lines'], 'line')} masked",
            )
        )
    if limited:
        lines.extend(
            (
                "",
                "> **Partial review**",
                "> Some changes were omitted by the local safety filters. "
                "Please inspect those changes manually.",
            )
        )
    for role, label in _LABELS.items():
        result = _checked_review(by_role[role])
        verdict = "No findings" if result.verdict == "pass" else "Changes suggested"
        if limited:
            verdict += " in reviewed code"
        lines.extend(("", f"### {label} · {verdict}", "", _line(result.summary)))
        if result.findings:
            lines.append("")
            lines.extend(f"- {_line(item)}" for item in result.findings)
    return "\n".join([*lines, "", _marker(head, base_sha)])


async def _api(env, path, payload=None):
    argv = ["gh", "api", "--hostname", "github.com", path]
    if payload is not None:
        argv.extend(["--method", "POST", "--input", "-"])
    try:
        output = await run(argv, env=env, stdin=json.dumps(payload) if payload else None, timeout=30)
        return json.loads(output)
    except (OSError, RuntimeError, ValueError):
        # Neither GitHub responses nor subprocess stderr belong in the outbox.
        raise RuntimeError("GitHub review request failed") from None


async def _actor_id(env, account: str) -> int:
    actor = await _api(env, "user")
    if (
        not isinstance(actor, dict)
        or str(actor.get("login", "")).casefold() != account.casefold()
        or type(actor.get("id")) is not int
        or actor["id"] <= 0
    ):
        raise StaleReview("The active GitHub account changed")
    return actor["id"]


def _required_id(record) -> int:
    if not isinstance(record, dict) or type(record.get("id")) is not int or record["id"] <= 0:
        raise RuntimeError("Invalid GitHub review response")
    return record["id"]


def _published_id(review, actor_id, head, base_sha):
    identity = _required_id(review)
    state = review.get("state")
    # A missing field is safe only if another field rules out our receipt.
    if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED", "PENDING"):
        return None
    if _required_id(review.get("user")) != actor_id:
        return None
    commit = review.get("commit_id")
    if not isinstance(commit, str) or not re.fullmatch("[a-fA-F0-9]{40}", commit):
        raise RuntimeError("Invalid GitHub review commit")
    if commit.lower() != head:
        return None
    body = review.get("body")
    if state != "COMMENTED" or not isinstance(body, str):
        raise RuntimeError("Incomplete GitHub review receipt")
    body = body.rstrip()
    if body.endswith(f"<!-- opswatch:pr-review:{head} -->"):
        raise StaleReview("An earlier review on this head did not record its base")
    return identity if body.endswith(_marker(head, base_sha)) else None


async def _existing(env, endpoint, actor_id, head, base_sha):
    # Recover the receipt after a lost POST response before attempting any new write.
    last_ids = set()
    for page in range(1, _MAX_HISTORY_PAGES + 1):
        reviews = await _api(env, f"{endpoint}?per_page={_PAGE_SIZE}&page={page}")
        if not isinstance(reviews, list) or len(reviews) > _PAGE_SIZE:
            raise RuntimeError("Invalid GitHub review list")
        for review in reviews:
            if identity := _published_id(review, actor_id, head, base_sha):
                return identity
        if len(reviews) < _PAGE_SIZE:
            return None
        last_id = reviews[-1]["id"]
        if last_id in last_ids:
            raise RuntimeError("GitHub repeated a review page")
        last_ids.add(last_id)
    # A full last page cannot prove that the next page has no receipt.
    raise RuntimeError("GitHub review history exceeded the page limit")


def _check_pull(pull, github: str, number: int, head: str, base: str, base_sha: str):
    try:
        matches = (
            pull["number"] == number
            and pull["base"]["repo"]["full_name"].casefold() == github.casefold()
            and pull["base"]["ref"] == base
            and pull["base"]["sha"] == base_sha
            and pull["state"] == "open"
            and pull["draft"] is False
            and pull["head"]["sha"] == head
        )
    except (KeyError, TypeError, AttributeError):
        matches = False
    if not matches:
        raise StaleReview("The PR is no longer ready at the reviewed commit")


async def publish_review(
    account: str,
    github: str,
    number: int,
    head: str,
    reviews: list[dict],
    *,
    base: str,
    base_sha: str,
    authorized: Callable[[], bool],
) -> str:
    """Reconcile receipts and publish only while the reviewed diff is current and authorized."""
    if (
        not all(isinstance(value, str) for value in (account, github, head, base, base_sha))
        or not re.fullmatch(r"[a-zA-Z0-9_-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", github)
        or github.split("/")[0].casefold() != account.casefold()
        or type(number) is not int
        or number <= 0
        or not re.fullmatch("[a-f0-9]{40}", head)
        or not base
        or not re.fullmatch("[a-f0-9]{40}", base_sha)
    ):
        raise StaleReview("Invalid GitHub review destination")
    body = _body(head, reviews, base_sha=base_sha)
    env = _github_environment(repair_environment())
    actor_id = await _actor_id(env, account)
    pull = f"repos/{github}/pulls/{number}"
    endpoint = f"{pull}/reviews"
    try:
        async with asyncio.timeout(_HISTORY_TIMEOUT):
            identity = await _existing(env, endpoint, actor_id, head, base_sha)
    except TimeoutError:
        raise RuntimeError("GitHub review history timed out") from None
    if not identity:
        # The CLI can switch accounts while we page through review history.
        if await _actor_id(env, account) != actor_id:
            raise StaleReview("The active GitHub account changed")
        _check_pull(await _api(env, pull), github, number, head, base, base_sha)
        if authorized() is not True:
            raise StaleReview("GitHub review publication is no longer authorized")
        posted = await _api(env, endpoint, {"commit_id": head, "event": "COMMENT", "body": body})
        identity = _published_id(posted, actor_id, head, base_sha)
        if not identity:
            raise RuntimeError("GitHub did not confirm the review")
    return f"https://github.com/{github}/pull/{number}#pullrequestreview-{identity}"
