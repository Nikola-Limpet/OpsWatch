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
_MAX_CALLS = 65  # 64 batches plus one possible citation correction.


def _path(row):
    link, identity = row.get("link"), row.get("threadId")
    if not isinstance(link, str) or not isinstance(identity, str) or not link.startswith(_ORIGIN):
        return None
    path = link[len(_ORIGIN) :]
    if _PATH.fullmatch(path) and path.split("/")[1] == quote(identity, safe=""):
        return path
    return None


def _paths(links, slot):
    """Read only numbered, local thread destinations from one role and review round."""
    calls = links.get(f"{slot}_calls")
    if not isinstance(calls, dict):
        return {}
    return {
        n: path
        for n in range(1, _MAX_CALLS + 1)
        if isinstance(path := calls.get(str(n)), str) and _PATH.fullmatch(path)
    }


class ThreadLinks:
    def __init__(self, store, ref, round_number=1):
        self.store = store
        self.key = _PREFIX + ref
        self.suffix = "2" if round_number == 2 else ""

    async def record(self, role, row, *, call=1):
        slot = role + self.suffix
        path = _path(row)
        if not path or slot not in _SLOTS or type(call) is not int or not 1 <= call <= _MAX_CALLS:
            return

        def save():
            with self.store.db as db:
                db.execute("BEGIN IMMEDIATE")
                links = self.store.get(self.key, {})
                if not isinstance(links, dict):
                    return
                # Startup discovery and the final receipt describe the same call.
                # Keep the original string slot readable by older dashboards.
                history = _paths(links, slot)
                previous = links.get(slot)
                if not history and call > 1 and isinstance(previous, str) and _PATH.fullmatch(previous):
                    history[1] = previous
                history[call] = path
                updated = {**links, slot: history[max(history)]}
                if max(history) > 1:
                    updated[f"{slot}_calls"] = {str(n): p for n, p in history.items()}
                if updated != links:
                    db.execute(
                        "INSERT OR REPLACE INTO state VALUES (?,?)",
                        (self.key, json.dumps(updated)),
                    )

        try:
            # Link persistence is best effort and must never replay or stall an agent.
            async with asyncio.timeout(3):
                await retry_write(save)
        except (TimeoutError, sqlite3.Error, ValueError, RecursionError) as error:
            logging.getLogger(__name__).warning("Could not save Nightly link (%s)", type(error).__name__)

    async def discover(self, command, project, title, role, model, *, call=1):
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
                    await self.record(role, matches[0], call=call)
                    return
            except (KeyError, TypeError, ValueError, OSError, RuntimeError):
                continue


@asynccontextmanager
async def watch_start(links, command, args, role, model, *, call=1):
    task = None
    if links and args[0] == "start":
        task = asyncio.create_task(
            links.discover(command, args[1], args[args.index("--title") + 1], role, model, call=call)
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
            history = {}
            for slot, latest in valid.items():
                paths = _paths(links, slot)
                if paths and paths[max(paths)] == latest:
                    history[slot] = [{"call": n, "path": path} for n, path in paths.items()]
            if history:
                jobs[name]["nightly_thread_history"] = history
