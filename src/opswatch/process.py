from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Callable
from typing import Any

from .redact import redact_text

MAX_OUTPUT = 4 * 1024 * 1024


async def run(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 30,
    stdin: str | None = None,
    cwd: str | None = None,
    stdout_limit: int = MAX_OUTPUT,
    failure_summary: Callable[[str], str] | None = None,
    binary: bool = False,
) -> str | bytes:
    process = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        cwd=cwd,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def read(stream, limit):
        result = bytearray()
        while chunk := await stream.read(65536):
            result.extend(chunk)
            if len(result) > limit:
                raise RuntimeError(f"{argv[0]} exceeded the output limit")
        if binary and stream is process.stdout:
            return bytes(result)
        return result.decode("utf-8", errors="replace")

    async def write():
        if stdin is not None:
            process.stdin.write(stdin.encode())
            await process.stdin.drain()
            process.stdin.close()

    # Drain both pipes while sending a potentially large diff. If one reader hits
    # the cap, cancel its siblings before draining the killed child to EOF.
    tasks = [
        asyncio.create_task(operation)
        for operation in (
            read(process.stdout, stdout_limit),
            read(process.stderr, MAX_OUTPUT),
            write(),
            process.wait(),
        )
    ]
    try:
        stdout, stderr, _, code = await asyncio.wait_for(asyncio.gather(*tasks), timeout)
    except BaseException:
        for task in tasks:
            task.cancel()
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await asyncio.gather(*tasks, return_exceptions=True)
        await process.communicate()
        raise
    if code:
        output = stderr or ("" if binary else stdout)
        if failure_summary:
            # The repair worker can request a bounded diagnostic before truncation.
            detail = await asyncio.to_thread(failure_summary, output)
        else:
            detail = redact_text(output, 700)
        raise RuntimeError(f"{argv[0]} exited {code}: {detail}")
    return stdout


def parse_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Some CLIs print a progress label before their JSON document.
        decoder = json.JSONDecoder()
        for i, char in enumerate(text):
            if char in "[{":
                try:
                    value, end = decoder.raw_decode(text[i:])
                    if not text[i + end :].strip():
                        return value
                except json.JSONDecodeError:
                    pass
    raise ValueError("CLI returned no valid JSON document")


def has_more(value: dict) -> bool:
    pagination = value.get("pagination") or {}
    return not isinstance(pagination, dict) or bool(
        value.get("hasMore") or pagination.get("hasMore") or pagination.get("next")
    )


_RECORD_FIELDS = {
    "message",
    "MESSAGE",
    "level",
    "path",
    "requestPath",
    "httpStatus",
    "responseStatusCode",
    "status",
}


def _log_rows(rows: list) -> tuple[list[dict], bool]:
    usable, incomplete = [], False
    for row in rows:
        if not isinstance(row, dict) or _RECORD_FIELDS.isdisjoint(row):
            incomplete = True
            continue
        usable.append(row)
        # Nested entries belong to their request. Keep the parent, including its
        # status, even when a child is unreadable.
        children = row.get("logs", [])
        incomplete |= (
            has_more(row)
            or not isinstance(children, list)
            or any(not isinstance(child, dict) or _RECORD_FIELDS.isdisjoint(child) for child in children)
        )
    return usable, incomplete


def _log_document(value) -> tuple[list[dict], bool]:
    if isinstance(value, list):
        return _log_rows(value)
    if not isinstance(value, dict):
        return [], True
    if not _RECORD_FIELDS.isdisjoint(value):
        return _log_rows([value])
    for key in ("logs", "entries", "data"):
        if key in value:
            if not isinstance(value[key], list):
                return [], True
            rows, incomplete = _log_rows(value[key])
            return rows, incomplete or has_more(value) or bool(value.get("error"))
    return [], True


def parse_log_page(text: str) -> tuple[list[dict], bool]:
    """Return usable records and whether any part of the page was incomplete."""
    try:
        return _log_document(json.loads(text))
    except json.JSONDecodeError:
        pass
    result = []
    incomplete = parsed = False
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rows, partial = _log_document(json.loads(line))
            parsed = True
            result.extend(rows)
            incomplete |= partial
        except json.JSONDecodeError:
            incomplete = True
    if text.strip() and not parsed:
        raise ValueError("log source returned nonempty output without JSON records")
    return result, incomplete


def parse_json_lines(text: str) -> list[dict]:
    return parse_log_page(text)[0]
