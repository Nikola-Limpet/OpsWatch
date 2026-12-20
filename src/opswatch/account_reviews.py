"""Opt-in account scope for the independent review queue, never for incident repairs."""

from __future__ import annotations

import hashlib
import json
import time
from typing import NamedTuple

from .owned_pulls import inventory
from .repairs import DailyLimitReached

ACCOUNT = "review_account"
AUTO_SINCE = "auto_review_since"
SCAN = "auto_review_scan"
BEGIN_IMMEDIATE = "BEGIN IMMEDIATE"


class Destination(NamedTuple):
    id: str
    github: str
    base: str = ""  # An account review can target any branch.


def read_state(db, name, default=None):
    if db is None:
        return default
    row = db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def _write(db, name, value):
    db.execute("INSERT OR REPLACE INTO state(name,value) VALUES (?,?)", (name, json.dumps(value)))


def _key(github, number):
    return f"{github.casefold()}#{number}"


def _repo_id(name):
    return "gh-" + hashlib.sha256(name.casefold().encode()).hexdigest()[:24]


def account_targets(scope):
    return {
        _repo_id(name): Destination(_repo_id(name), name)
        for name in scope["repositories"]
        if name.split("/")[0].casefold() == scope["account"].casefold()
    }


def withdraw_publication(db):
    db.execute(
        "UPDATE pr_reviews SET publish=0,comment_status='skipped' "
        "WHERE publish=1 AND (status IN ('queued','reviewing') OR comment_status='pending')"
    )


def _disable_comments(requests, account):
    # Revocation must work while offline. Advance the revision so an old scan
    # cannot grant itself permission after publication is turned back on.
    with requests.db as db:
        db.execute(BEGIN_IMMEDIATE)
        scope = requests.store.get(ACCOUNT)
        if not scope:
            return False
        if scope["account"].casefold() != account.casefold():
            raise ValueError("Disable automatic reviews before switching GitHub accounts.")
        scope["post_comments"] = False
        scope["revision"] = scope.get("revision", 0) + 1
        _write(db, ACCOUNT, scope)
        withdraw_publication(db)
        return True


async def enable_account(requests, account, post_comments, *, baseline=None):
    """Record current open heads without reviewing historical PRs on first activation."""
    if not post_comments and _disable_comments(requests, account):
        return
    since = time.time()
    previous = requests.store.get(ACCOUNT)
    login, repos = await inventory(account)
    with requests.db as db:
        db.execute(BEGIN_IMMEDIATE)
        existing = requests.store.get(ACCOUNT)
        if existing != previous:
            raise ValueError("Review settings changed while verifying the GitHub account. Please retry.")
        if existing and existing["account"] != login:
            raise ValueError("Disable automatic reviews before switching GitHub accounts.")
        if existing and requests.store.get(AUTO_SINCE) is not None:
            existing["post_comments"] = post_comments
            _write(db, ACCOUNT, existing)
            return
        if baseline is None:
            heads = {
                _key(name, pull.number): pull.head
                for name, pulls in repos.items()
                for pull in pulls
                if pull.created < since
            }
        else:
            if baseline["account"] != login:
                raise ValueError("Wrong GitHub account for the initial review snapshot")
            since, heads = baseline["since"], baseline["heads"]
        scope = {"account": login, "post_comments": post_comments, "repositories": sorted(repos)}
        _write(db, ACCOUNT, scope)
        _write(db, AUTO_SINCE, since)
        _write(db, "review_heads", {key: [head, None] for key, head in heads.items()})
        _write(db, SCAN, None)
        db.execute(
            "UPDATE pr_reviews SET status='interrupted',updated=?,error='Review scope changed.' "
            "WHERE auto_since IS NOT NULL AND status='queued'",
            (time.time(),),
        )


def _pending_since(pull, old, since, now):
    if not old:
        return pull.created if pull.created >= since else None
    return old[1] if old[0] == pull.head else now


def _eligible(repos, previous, since, now):
    """Keep the current open heads and their original place in the backlog."""
    observed, candidates = {}, []
    for github, pulls in repos.items():
        for pull in pulls:
            key = _key(github, pull.number)
            queued_at = _pending_since(pull, previous.get(key), since, now)
            observed[key] = [pull.head, queued_at]
            if queued_at is not None and not pull.draft:
                candidates.append((queued_at, github, pull))
    return observed, sorted(candidates, key=lambda item: (item[0], item[1], item[2].number))


def _release_unready(db, candidates, since):
    # A queued PR can close or return to draft while the machine is offline.
    # Retain its history but release the reservation until it is ready again.
    ready = {_key(name, pr.number) for _, name, pr in candidates}
    queued = db.execute(
        "SELECT id,github,number FROM pr_reviews WHERE auto_since=? AND status='queued'",
        (since,),
    ).fetchall()
    db.executemany(
        "UPDATE pr_reviews SET status='interrupted',expected_head=NULL,updated=?,"
        "error='PR is no longer ready for automatic review.' WHERE id=?",
        [(time.time(), row[0]) for row in queued if _key(row[1], row[2]) not in ready],
    )


def _reserve(requests, candidates, since, scope):
    # The latest push replaces an obsolete waiting head. An in-flight job
    # still rechecks its pinned revision before publishing.
    queued = 0
    reviewed, reserved = set(), set()
    for github, number, head, status in requests.db.execute(
        "SELECT github,number,expected_head,status FROM pr_reviews WHERE auto_since=?", (since,)
    ):
        reviewed.add((github.casefold(), number, head))
        if status == "queued":
            reserved.add((github.casefold(), number))
    # Refresh stale reservations even if the oldest unreserved PR would hit the quota.
    candidates.sort(key=lambda entry: (entry[1].casefold(), entry[2].number) not in reserved)
    for index, (_, github, pull) in enumerate(candidates):
        if (github.casefold(), pull.number, pull.head) in reviewed:
            continue
        try:
            job = requests.enqueue(
                _repo_id(github),
                pull.number,
                auto_since=since,
                expected_head=pull.head,
                base=pull.base,
                approval=scope,
            )
        except DailyLimitReached:
            pending = sum(
                (name.casefold(), pr.number, pr.head) not in reviewed for _, name, pr in candidates[index:]
            )
            return queued, pending
        if job:
            queued += 1
    return queued, 0


async def scan_account(requests, scope, since):
    now = time.time()
    try:
        _, repos = await inventory(scope["account"])
    except ValueError:
        if requests.store.get(AUTO_SINCE) == since:
            requests.store.set(
                SCAN,
                {
                    "since": since,
                    "checked": 0,
                    "failed": max(1, len(scope["repositories"])),
                    "queued": 0,
                    "limit_reached": False,
                    "finished_at": time.time(),
                },
            )
        return
    observed, candidates = _eligible(repos, requests.store.get("review_heads", {}), since, now)
    with requests.db as db:
        db.execute(BEGIN_IMMEDIATE)
        if requests.store.get(AUTO_SINCE) != since or requests.store.get(ACCOUNT) != scope:
            return
        scope["repositories"] = sorted(repos)
        _write(db, ACCOUNT, scope)
        _write(db, "review_heads", observed)
        _release_unready(db, candidates, since)
    queued, pending = _reserve(requests, candidates, since, scope)
    if requests.store.get(AUTO_SINCE) == since:
        requests.store.set(
            SCAN,
            {
                "since": since,
                "checked": len(repos),
                "failed": 0,
                "queued": queued,
                "waiting": pending,
                "limit_reached": pending > 0,
                "finished_at": time.time(),
            },
        )
