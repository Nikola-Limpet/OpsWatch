"""Desktop coding turns for an OpsWatch-owned repair worktree."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .nightly_links import watch_start
from .process import run


def use_nightly() -> bool:
    backend = os.environ.get("OPSWATCH_CODING_BACKEND", "codex")
    if backend not in ("codex", "t3-nightly"):
        raise ValueError("Unknown OPSWATCH_CODING_BACKEND")
    return backend == "t3-nightly"


def thread_title(job: dict, github: str) -> str:
    if job.get("number"):
        task = f"Fix PR #{job['number']}"
    else:
        task = f"Repair {job['incident']}"
        target = job.get("evidence", {}).get("target")
        if isinstance(target, str) and re.fullmatch(r"[\w.-]{1,60}", target):
            task += f" on {target}"
    return f"OpsWatch · {github} · {task} · {job['id']}"


async def coding_turn(*, job, github, tree, schema, prompt, model, reasoning, timeout, env, links=None):
    """Start in the exact checkout, then reuse the same conversation for a correction."""
    cli = str(Path.home() / ".t3/bin/t3")
    title = thread_title(job, github)
    tree = tree.resolve(strict=True)
    previous = job.get("t3_thread_id")

    async def command(*args, message=None):
        try:
            return await run([cli, *args], env=env, stdin=message, timeout=timeout if message else 30)
        except (OSError, RuntimeError, ValueError):
            # CLI diagnostics can include prompts, replies or local auth details.
            raise RuntimeError(
                f"T3 Code Nightly could not complete {title}. Check the desktop thread before retrying. "
                "A stopped worker or timeout does not stop a desktop turn."
            ) from None

    async def verify(thread_id):
        threads = json.loads(await command("thread", "list", "--project", str(tree), "--json"))
        for row in threads if isinstance(threads, list) else []:
            if (
                isinstance(row, dict)
                and row.get("threadId") == thread_id
                and row.get("runtimeMode") == "full-access"
                and row.get("providerInstanceId") == "codex"
                and row.get("model") == model
            ):
                if links:
                    links.record("coding", row)
                return
        raise ValueError("Could not verify the full-access Nightly coding thread and model")

    if "nightly" not in await command("--version"):
        raise ValueError("Open T3 Code Nightly and install its bundled t3 CLI")
    if previous:
        await verify(previous)
        args = ["send", previous]
    else:
        added = await command("project", "add", str(tree), "--title", title)
        project = re.match(r"Added project ([a-zA-Z0-9-]+) ", added)
        if not project:
            raise ValueError("T3 Code Nightly did not confirm the new worktree project")
        args = [
            "start",
            project[1],
            "--title",
            title,
            "--provider",
            "codex",
            "--model",
            model,
            "--option",
            f"reasoningEffort={reasoning}",
        ]
    async with watch_start(links, command, args, "coding", model):
        response = json.loads(
            await command(
                "thread",
                *args,
                "--output-schema",
                str(schema.resolve()),
                "--wait",
                "--json",
                "-",
                message=prompt,
            )
        )
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise ValueError("T3 Code Nightly did not finish the coding turn")
    identity = response.get("threadId")
    if not isinstance(identity, str) or not identity or (previous and identity != previous):
        raise ValueError("T3 Code Nightly returned an unexpected thread")
    await verify(identity)
    job["t3_thread_id"] = identity
    return response.get("output")
