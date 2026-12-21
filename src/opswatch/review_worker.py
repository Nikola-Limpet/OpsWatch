"""Run standalone reviews and their GitHub outbox independently of incident repairs."""

from __future__ import annotations

import asyncio
import fcntl
import json
import signal
import time

from .account_reviews import ACCOUNT, AUTO_SINCE
from .auto_reviews import discovery
from .repository_scans import RepositoryScans
from .review_comment import publish_review
from .reviews import PullRequests, saved_review
from .security_scan import advisory_snapshot
from .storage import retry_write, write_row


def _authorized(requests, row):
    scope = requests.store.get(ACCOUNT)
    return bool(
        scope
        and scope["post_comments"]
        and row["auto_since"] is not None
        and requests.store.get(AUTO_SINCE) == row["auto_since"]
        and row["github"] in scope["repositories"]
        and row["github"].split("/")[0].casefold() == scope["account"].casefold()
        and row["expected_head"] == row["head_sha"]
        and row["base"]
        and row["base_sha"]
        and requests.db.execute(
            "SELECT 1 FROM pr_reviews WHERE id=? AND publish=1 AND comment_status='pending'",
            (row["id"],),
        ).fetchone()
    )


async def _send(requests, row):
    try:
        if not _authorized(requests, row):
            return "skipped", None
        reports, _ = saved_review(row)
        url = await publish_review(
            row["github"].split("/")[0],
            row["github"],
            row["number"],
            row["head_sha"],
            reports,
            base=row["base"],
            base_sha=row["base_sha"],
            authorized=lambda: _authorized(requests, row),
        )
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return "skipped", None
    except (OSError, RuntimeError):
        return ("failed" if row["comment_attempts"] >= 5 else "pending"), None
    return "posted", url


async def deliver_one(requests):
    row = requests.db.execute(
        "SELECT * FROM pr_reviews WHERE comment_status='pending' AND comment_retry_at<=? "
        "ORDER BY comment_retry_at,id LIMIT 1",
        (time.time(),),
    ).fetchone()
    if row is None:
        return
    status, url = await _send(requests, row)
    now = time.time()
    retry_at = now + 60 * (2 ** row["comment_attempts"]) if status == "pending" else 0
    # Revocation may have skipped this row during the POST. Only a verified
    # receipt for this exact revision can replace that decision. Keep publish=0.
    await write_row(
        requests.db,
        "UPDATE pr_reviews SET comment_status=:outcome,comment_url=:url,comment_retry_at=:retry_at,"
        "comment_attempts=comment_attempts+1,updated=:now "
        "WHERE id=:id AND created=:created AND github=:github AND number=:number AND base=:base "
        "AND auto_since IS :auto_since AND expected_head IS :expected_head "
        "AND head_sha IS :head_sha AND base_sha IS :base_sha "
        "AND (comment_status='pending' OR (comment_status='skipped' AND publish=0 "
        "AND :outcome='posted' AND :url IS NOT NULL))",
        dict(row, outcome=status, url=url, retry_at=retry_at, now=now),
    )


async def _consume(requests):
    while True:
        if job := await retry_write(requests.claim):
            await requests.execute(job)
        else:
            await asyncio.sleep(3)


async def _deliver(requests):
    # A long PR can span many batches. Older comments must still be reconciled
    # while its reviewers are busy. Only this task owns the outbox.
    while True:
        await deliver_one(requests)
        await asyncio.sleep(3)


def _pulse(requests):
    advisories = advisory_snapshot()
    with requests.db as db:
        db.executemany(
            "INSERT OR REPLACE INTO state VALUES (?,?)",
            (("review_heartbeat", json.dumps(time.time())), ("scan_advisories", json.dumps(advisories))),
        )


async def _heartbeat(requests):
    while True:
        await retry_write(_pulse, requests)
        await asyncio.sleep(5)


async def serve(config, store):
    with (store.directory / "review.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous_timeout = store.db.execute("PRAGMA busy_timeout").fetchone()[0]
        store.db.execute("PRAGMA busy_timeout=75")
        try:
            await _serve(config, store)
        finally:
            store.db.execute(f"PRAGMA busy_timeout={previous_timeout}")


async def _serve(config, store):
    requests = await retry_write(lambda: PullRequests(config, store))
    scans = await retry_write(lambda: RepositoryScans(requests))
    await retry_write(requests.recover_interrupted)
    await retry_write(scans.recover_interrupted)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with discovery(requests), asyncio.TaskGroup() as group:
            heartbeat = group.create_task(_heartbeat(requests))
            worker = group.create_task(_consume(requests))
            scanner = group.create_task(_consume(scans))
            delivery = group.create_task(_deliver(requests))
            await stop.wait()
            worker.cancel()
            scanner.cancel()
            delivery.cancel()
            heartbeat.cancel()
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)
        try:
            async with asyncio.timeout(2):
                await retry_write(requests.recover_interrupted)
                await retry_write(scans.recover_interrupted)
                await retry_write(lambda: store.set("review_heartbeat", 0))
        except TimeoutError:
            # The next worker will recover these jobs under the same file lock.
            pass
