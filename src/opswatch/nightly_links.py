"""Local-only links from OpsWatch jobs to desktop threads, independent of agent output."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import quote

from .storage import retry_write

_UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_PATH = re.compile(rf"{_UUID}/(?:mcp%3A)?{_UUID}")
_SLOTS = ("coding", "bugs", "quality", "bugs2", "quality2")
_ORIGIN = "https://app.t3.codes/threads/"
_PREFIX = "nightly_threads:"


def _path(row):
    link, identity = row.get("link"), row.get("threadId")
    if not isinstance(link, str) or not isinstance(identity, str) or not link.startswith(_ORIGIN):
        return None
    path = link[len(_ORIGIN) :]
    if _PATH.fullmatch(path) and path.split("/")[1] == quote(identity, safe=""):
        return path
    return None


class ThreadLinks:
    def __init__(self, store, ref, round_number=1):
        self.store = store
        self.key = _PREFIX + ref
        self.suffix = "2" if round_number == 2 else ""

    async def record(self, role, row):
        path = _path(row)
        if not path:
            return

        def save():
            with self.store.db as db:
                db.execute("BEGIN IMMEDIATE")
                links = self.store.get(self.key, {})
                slot = role + self.suffix
                if isinstance(links, dict) and links.get(slot) != path:
                    db.execute(
                        "INSERT OR REPLACE INTO state VALUES (?,?)",
                        (self.key, json.dumps({**links, slot: path})),
                    )

        try:
            # Link persistence is best effort and must never replay or stall an agent.
            async with asyncio.timeout(3):
                await retry_write(save)
        except (TimeoutError, sqlite3.Error, ValueError, RecursionError) as error:
            logging.getLogger(__name__).warning("Could not save Nightly link (%s)", type(error).__name__)

    async def discover(self, command, project, title, role, model):
        # --wait emits its receipt only at completion. During startup only accept
        # one newly created thread in this project with the exact job/role title.
        started = time.time() - 1
        for delay in (2, 4, 8):
            await asyncio.sleep(delay)
            try:
                rows = json.loads(await command("thread", "list", "--project", project, "--json"))
                if not isinstance(rows, list):
                    return
                matches = [
                    row
                    for row in rows
                    if isinstance(row, dict)
                    and row.get("projectId") == project
                    and row.get("title") == title
                    and row.get("createdBy") == "agent"
                    and row.get("providerInstanceId") == "codex"
                    and row.get("model") == model
                    and row.get("runtimeMode") == "full-access"
                    and datetime.fromisoformat(row["createdAt"]).timestamp() >= started
                ]
                if len(matches) == 1:
                    await self.record(role, matches[0])
                    return
            except (KeyError, TypeError, ValueError, OSError, RuntimeError):
                continue


@asynccontextmanager
async def watch_start(links, command, args, role, model):
    task = None
    if links and args[0] == "start":
        task = asyncio.create_task(
            links.discover(command, args[1], args[args.index("--title") + 1], role, model)
        )
    try:
        yield
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def attach_threads(db, repairs, reviews):
    """Only attach links for jobs already visible in this local snapshot."""
    jobs = {_PREFIX + job["id"]: job for job in repairs + reviews}
    for review in reviews:
        if fix := review.get("fix", {}).get("job"):
            jobs[_PREFIX + fix["id"]] = fix
    if not jobs:
        return
    rows = db.execute(
        "SELECT name,value FROM state WHERE name IN (SELECT value FROM json_each(?))",
        (json.dumps(list(jobs)),),
    )
    for name, value in rows:
        try:
            links = json.loads(value)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(links, dict):
            continue
        valid = {
            key: links[key]
            for key in _SLOTS
            if isinstance(links.get(key), str) and _PATH.fullmatch(links[key])
        }
        if valid:
            jobs[name]["nightly_threads"] = valid
