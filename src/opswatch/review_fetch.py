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
_HEADER = re.compile(
    r"^diff --git (?:\"a/((?:[^\"\\]|\\.)+)\"|a/([^\s\"\\]+)) (?:\"b/((?:[^\"\\]|\\.)+)\"|b/([^\s\"\\]+))$"
)
_BINARY = re.compile(
    r"^Binary files (?:\"a/((?:[^\"\\]|\\.)+)\"|a/(.+)|/dev/null) "
    r"and (?:\"b/((?:[^\"\\]|\\.)+)\"|b/(.+)|/dev/null) differ$"
)
_INCOMPLETE = "The diff does not cover all reported files and changes. Review manually."
_GIT_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


class Revision(NamedTuple):
    base: str
    head: str
    files: int
    branch: str
    additions: int
    deletions: int


def _unquote_git_path(text):
    out = bytearray()
    index = 0
    while index < len(text):
        ch = text[index]
        if ch == "\\" and index + 1 < len(text):
            nxt = text[index + 1]
            if nxt in _GIT_ESCAPES:
                out.append(_GIT_ESCAPES[nxt])
                index += 2
                continue
            if index + 3 < len(text) and all(c in "01234567" for c in text[index + 1 : index + 4]):
                out.append(int(text[index + 1 : index + 4], 8))
                index += 4
                continue
        out.extend(ch.encode())
        index += 1
    return out.decode("utf-8", errors="surrogateescape")


def _extract_pair(match):
    if not match:
        return ()
    old = _unquote_git_path(match[1]) if match[1] is not None else match[2]
    new = _unquote_git_path(match[3]) if match[3] is not None else match[4]
    return tuple(path for path in (old, new) if path)


def _diff_stats(patch):
    # A truncated last file can still have a perfectly valid file header.
    if not patch.startswith("diff --git ") or not patch.endswith("\n"):
        return None
    files = additions = deletions = 0
    hunk = False
    current_paths = ()
    binary_paths = set()
    for line in diff_lines(patch):
        if line.startswith("diff --git "):
            files += 1
            hunk = False
            current_paths = _extract_pair(_HEADER.fullmatch(line.removesuffix("\n")))
        elif line.startswith("@@ "):
            hunk = True
        elif not hunk and line.startswith("Binary files "):
            paths = _extract_pair(_BINARY.fullmatch(line.removesuffix("\n"))) or current_paths
            binary_paths.update(paths)
        elif not hunk and line.startswith("GIT binary patch"):
            binary_paths.update(current_paths)
        elif hunk:
            additions += line.startswith("+")
            deletions += line.startswith("-")
    return files, additions, deletions, frozenset(binary_paths)


def _complete(patch, revision):
    stats = _diff_stats(patch)
    return stats is not None and stats[:3] == (revision.files, revision.additions, revision.deletions)


def _parse_numstat_z(output, binary_paths):
    additions = deletions = 0
    fields = output.split("\0")
    index = 0
    while index < len(fields) and fields[index]:
        parts = fields[index].split("\t", 2)
        if len(parts) < 3:
            break
        add_s, del_s, path = parts
        if path == "":
            if index + 2 >= len(fields):
                break
            paths = (fields[index + 1], fields[index + 2])
            index += 3
        else:
            paths = (path,)
            index += 1
        if add_s == "-" or del_s == "-":
            continue
        if any(candidate in binary_paths for candidate in paths):
            additions += int(add_s)
            deletions += int(del_s)
    return additions, deletions


async def _git_diff(github, revision, env, runner):
    base, head = revision.base, revision.head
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
        patch = await runner(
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
        stats = _diff_stats(patch)
        if stats is None or stats[0] != revision.files:
            raise ValueError(_INCOMPLETE)
        files, additions, deletions, binary_paths = stats
        if (additions, deletions) == (revision.additions, revision.deletions):
            return patch
        if not binary_paths:
            raise ValueError(_INCOMPLETE)
        # Pinned local git diff honors .gitattributes (-diff), emitting binary
        # entries for marked text assets while GitHub counts their lines. Verify
        # the exact deficit belongs to those binary-marked paths alone using a
        # NUL-delimited full numstat (avoiding pathspec wildcards and ARG_MAX).
        numstat = await runner(
            [
                *git,
                "diff",
                "--numstat",
                "-z",
                "--no-ext-diff",
                "--no-textconv",
                "--find-renames",
                "--submodule=short",
                ancestor,
                head,
                "--",
            ],
            env=isolated,
            cwd=directory,
            timeout=60,
            stdout_limit=MAX_DIFF_BYTES,
        )
        extra_add, extra_del = _parse_numstat_z(numstat, binary_paths)
        if (files, additions + extra_add, deletions + extra_del) != (
            revision.files,
            revision.additions,
            revision.deletions,
        ):
            raise ValueError(_INCOMPLETE)
        return patch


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
        return await _git_diff(github, revision, env, runner)
    except RuntimeError as exc:
        if "exceeded the output limit" in str(exc):
            limit = MAX_DIFF_BYTES // (1024 * 1024)
            raise ValueError(f"PR diff exceeded the {limit} MiB input limit. Review manually.") from None
        raise RuntimeError("Could not read the pinned PR diff") from None
