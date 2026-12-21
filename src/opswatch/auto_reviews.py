"""Discover new, ready GitHub pull requests without running their code."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from contextlib import asynccontextmanager

from .account_reviews import ACCOUNT, BEGIN_IMMEDIATE, SCAN, _write, scan_account
from .github_pulls import open_pulls
from .repairs import DailyLimitReached
from .reviews import AUTO_SINCE, SCAN_INTERVAL, PullRequests
from .storage import retry_write

log = logging.getLogger(__name__)


async def scan(requests: PullRequests):
    since = requests.store.get(AUTO_SINCE)
    if since is None:
        return
    if scope := requests.store.get(ACCOUNT):
        return await scan_account(requests, scope, since)
    checked = failed = 0
    candidates = []
    open_keys = {}
    for repo in requests.destinations():
        if requests.store.get(AUTO_SINCE) != since:
            return
        try:
            pulls = await open_pulls(repo, since)
        except (OSError, RuntimeError, ValueError) as exc:
            # Command output can contain private repository data.
            log.warning("Cannot check for PRs on %s (%s)", repo.id, type(exc).__name__)
            failed += 1
            continue
        checked += 1
        open_keys.update({(repo.github.casefold(), number): observed_ns for _, number, observed_ns in pulls})
        seen = requests.reviewed_numbers(repo.github)
        candidates.extend((created, repo.id, number) for created, number, _ in pulls if number not in seen)

    # Never move the cutoff on a scan. Open drafts, missed polls and budget
    # overflow remain discoverable, even after restarting the worker.
    return await retry_write(_save_scan, requests, candidates, since, checked, failed, open_keys)


def _save_scan(requests, candidates, since, checked, failed, open_keys):
    with requests.db as db:
        db.execute(BEGIN_IMMEDIATE)
        if requests.store.get(AUTO_SINCE) != since or requests.store.get(ACCOUNT):
            return
        queued, limited = _queue_oldest(requests, candidates, since)
        _write(
            db,
            SCAN,
            {
                "since": since,
                "finished_at": time.time(),
                "checked": checked,
                "failed": failed,
                "queued": queued,
                "limit_reached": limited,
            },
        )
        return open_keys


def _queue_oldest(requests, candidates, since):
    queued = 0
    for _, repository, number in sorted(candidates):
        try:
            if requests.enqueue(repository, number, auto_since=since):
                queued += 1
        except DailyLimitReached:
            return queued, True
        except ValueError:
            # Eligibility can change while the GitHub requests are in flight.
            log.warning("Cannot verify the saved review settings for %s", repository)
    return queued, False


async def _watch(requests: PullRequests):
    """Keep network waits out of the worker heartbeat and repair cancellation loop."""
    while True:
        try:
            since = requests.store.get(AUTO_SINCE)
            if since is None:
                await asyncio.sleep(5)
                continue
            open_keys = await scan(requests)
            if open_keys is not None:
                await requests.refresh_states(open_keys, since)
        except (sqlite3.Error, ValueError, LookupError, AttributeError, TypeError, RecursionError) as exc:
            log.warning("Automatic PR scan postponed (%s)", type(exc).__name__)
        await asyncio.sleep(SCAN_INTERVAL)


@asynccontextmanager
async def discovery(requests: PullRequests):
    task = asyncio.create_task(_watch(requests))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
