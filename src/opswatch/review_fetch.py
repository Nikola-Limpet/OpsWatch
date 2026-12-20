"""Read a complete PR diff, including changes too large for GitHub's diff endpoint."""

from __future__ import annotations

import os
import re
import tempfile
from typing import NamedTuple

from .repairs import GITHUB_GIT
from .review_batches import MAX_DIFF_BYTES, diff_lines

_SHA = re.compile("[0-9a-f]{40}")
_LARGE_DIFF = re.compile(r"HTTP 406|exceeded the output limit|diff (?:is too large|exceed|too large)", re.I)


class Revision(NamedTuple):
    base: str
    head: str
    files: int
    branch: str
    additions: int
    deletions: int


def _complete(patch, revision, *, allow_binary_omission=False):
    # A truncated last file can still have a perfectly valid file header.
    if not patch.startswith("diff --git ") or not patch.endswith("\n"):
        return False
    files = additions = deletions = binary_files = 0
    hunk = False
    for line in diff_lines(patch):
        if line.startswith("diff --git "):
            files += 1
            hunk = False
        elif line.startswith("@@ "):
            hunk = True
        elif not hunk and (line.startswith("Binary files ") or line.startswith("GIT binary patch")):
            binary_files += 1
        elif hunk:
            additions += line.startswith("+")
            deletions += line.startswith("-")
    if files != revision.files:
        return False
    if (additions, deletions) == (revision.additions, revision.deletions):
        return True
    # Pinned local git diff honors .gitattributes (-diff), emitting binary
    # markers for marked text assets while GitHub still counts their lines.
    return (
        allow_binary_omission
        and binary_files > 0
        and additions <= revision.additions
        and deletions <= revision.deletions
    )


async def _git_diff(github, base, head, env, runner):
    # PRs show changes since the merge base. Comparing directly with today's
    # base tip would report unrelated commits as deletions in the PR.
    compare = f"repos/{github}/compare/{base}...{head}?per_page=1"
    merge_base = await runner(
        ["gh", "api", "--hostname", "github.com", compare, "--jq", ".merge_base_commit.sha"],
        env=env,
        timeout=60,
    )
    ancestor = merge_base.strip()
    if not _SHA.fullmatch(ancestor):
        raise ValueError("Could not verify the PR merge base. Review manually.")

    # No worktree, repository scripts, submodules, filters or user Git configuration.
    # Use gh for private repositories, including lazy reads of changed blobs.
    isolated = {
        **env,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_TERMINAL_PROMPT": "0",
    }
    git = [
        *GITHUB_GIT,
        "-c",
        f"core.attributesFile={os.devnull}",
        "-c",
        "http.followRedirects=false",
        "-c",
        f"remote.origin.url=https://github.com/{github}.git",
        "-c",
        "remote.origin.promisor=true",
        "-c",
        "remote.origin.partialclonefilter=blob:none",
    ]
    with tempfile.TemporaryDirectory(prefix="opswatch-diff-") as directory:
        await runner([*git, "init", "--bare", "--template="], env=isolated, cwd=directory, timeout=30)
        await runner(
            [
                *git,
                "fetch",
                "--depth=1",
                "--no-tags",
                "--no-recurse-submodules",
                "--filter=blob:none",
                "--no-auto-maintenance",
                "origin",
                ancestor,
                head,
            ],
            env=isolated,
            cwd=directory,
            timeout=180,
        )
        return await runner(
            [
                *git,
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--find-renames",
                "--submodule=short",
                ancestor,
                head,
                "--",
            ],
            # A bare repository has no checked out .gitattributes. Use the PR's
            # declarations for binary files without enabling external drivers.
            env={**isolated, "GIT_ATTR_SOURCE": head},
            cwd=directory,
            timeout=180,
            stdout_limit=MAX_DIFF_BYTES,
        )


async def fetch_diff(job, args, env, revision, *, runner):
    """Caller verifies the pinned revision before and after this read."""
    base, head = revision.base, revision.head
    github = job["github"]
    if not (
        re.fullmatch(r"[a-zA-Z0-9_-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", github)
        and _SHA.fullmatch(base)
        and _SHA.fullmatch(head)
        and args == [str(job["number"]), "--repo", github]
    ):
        raise ValueError("Invalid PR diff destination")
    try:
        patch = await runner(["gh", "pr", "diff", *args, "--color", "never"], env=env, timeout=120)
    except RuntimeError as exc:
        if not _LARGE_DIFF.search(str(exc)):
            raise RuntimeError("Could not read the GitHub diff") from None
    else:
        if _complete(patch, revision):
            return patch
    try:
        patch = await _git_diff(github, base, head, env, runner)
    except RuntimeError as exc:
        if "exceeded the output limit" in str(exc):
            limit = MAX_DIFF_BYTES // (1024 * 1024)
            raise ValueError(f"PR diff exceeded the {limit} MiB input limit. Review manually.") from None
        raise RuntimeError("Could not read the pinned PR diff") from None
    if not _complete(patch, revision, allow_binary_omission=True):
        raise ValueError("The diff does not cover all reported files and changes. Review manually.")
    return patch
