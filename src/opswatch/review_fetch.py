"""Read a complete PR diff, including changes too large for GitHub's diff endpoint."""

from __future__ import annotations

import os
import re
import tempfile
from typing import NamedTuple

from .repairs import GITHUB_GIT
from .review_batches import MAX_DIFF_BYTES, diff_lines

_SHA = re.compile("[0-9a-f]{40}")
_STAT_COUNT = re.compile(r"\d{1,12}", re.ASCII)
_LARGE_DIFF = re.compile(r"HTTP 406|exceeded the output limit|diff (?:is too large|exceed|too large)", re.I)
_INCOMPLETE = "The diff does not cover all reported files and changes. Review manually."


class Revision(NamedTuple):
    base: str
    head: str
    files: int
    branch: str
    additions: int
    deletions: int


def _diff_stats(patch):
    # A truncated last file can still have a perfectly valid file header.
    if not patch.startswith("diff --git ") or not patch.endswith("\n"):
        return None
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
    return files, additions, deletions, binary_files


def _complete(patch, revision):
    stats = _diff_stats(patch)
    return stats is not None and stats[:3] == (revision.files, revision.additions, revision.deletions)


def _parse_numstat_z(output):
    if output and not output.endswith("\0"):
        raise ValueError(_INCOMPLETE)
    entries = {}
    fields = output[:-1].split("\0") if output else []
    index = 0
    while index < len(fields):
        parts = fields[index].split("\t", 2)
        if len(parts) != 3:
            raise ValueError(_INCOMPLETE)
        add_s, del_s, path = parts
        if path == "":
            if index + 2 >= len(fields):
                raise ValueError(_INCOMPLETE)
            key = (fields[index + 1], fields[index + 2])
            index += 3
        else:
            key = (path,)
            index += 1
        if key in entries or not all(key) or any("\ufffd" in name for name in key):
            raise ValueError(_INCOMPLETE)
        if add_s == "-" and del_s == "-":
            entries[key] = None
        elif _STAT_COUNT.fullmatch(add_s) and _STAT_COUNT.fullmatch(del_s):
            entries[key] = (int(add_s), int(del_s))
        else:
            raise ValueError(_INCOMPLETE)
    return entries


async def _verify_binary_deficit(git, ancestor, head, stats, revision, isolated, directory, runner, renames):
    # Pinned local git diff honors .gitattributes (-diff), emitting binary
    # entries for marked text assets while GitHub counts their lines. Ask
    # Git authoritatively which paths were binary-marked and verify the
    # exact line deficit belongs to those paths alone.
    files, additions, deletions, binary_files = stats
    numstat_cmd = [
        *git,
        "diff",
        "--numstat",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
        renames,
        "--submodule=short",
        ancestor,
        head,
        "--",
    ]
    attr_stat = _parse_numstat_z(
        await runner(
            numstat_cmd,
            env={**isolated, "GIT_ATTR_SOURCE": head},
            cwd=directory,
            timeout=60,
            stdout_limit=MAX_DIFF_BYTES,
        )
    )
    attr_binary = sum(value is None for value in attr_stat.values())
    attr_add = sum(value[0] for value in attr_stat.values() if value is not None)
    attr_del = sum(value[1] for value in attr_stat.values() if value is not None)
    if (len(attr_stat), attr_binary, attr_add, attr_del) != (files, binary_files, additions, deletions):
        raise ValueError(_INCOMPLETE)
    raw_stat = _parse_numstat_z(
        await runner(
            numstat_cmd,
            env=isolated,
            cwd=directory,
            timeout=60,
            stdout_limit=MAX_DIFF_BYTES,
        )
    )
    # Never attribute a missing text record or a different rename pairing to a binary file.
    if attr_stat.keys() != raw_stat.keys():
        raise ValueError(_INCOMPLETE)
    extra_add = extra_del = 0
    for key, visible in attr_stat.items():
        raw = raw_stat[key]
        if visible is not None and raw != visible:
            raise ValueError(_INCOMPLETE)
        if visible is None and raw is not None:
            extra_add += raw[0]
            extra_del += raw[1]
    if (files, additions + extra_add, deletions + extra_del) != (
        revision.files,
        revision.additions,
        revision.deletions,
    ):
        raise ValueError(_INCOMPLETE)


async def _git_diff(github, number, revision, env, runner):
    # PRs show changes since the merge base. Comparing directly with today's
    # base tip would report unrelated commits as deletions in the PR.
    base, head = revision.base, revision.head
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
                f"{ancestor}:refs/opswatch/ancestor",
                f"refs/pull/{number}/head:refs/opswatch/head",
            ],
            env=isolated,
            cwd=directory,
            timeout=180,
        )
        # The advertised pull ref works for forks but can move during fetch. Resolve
        # both objects before trusting attributes or diffing any of the retrieved data.
        resolved = await runner(
            [
                *git,
                "rev-parse",
                "--revs-only",
                "--end-of-options",
                "refs/opswatch/ancestor^{commit}",
                "refs/opswatch/head^{commit}",
            ],
            env=isolated,
            cwd=directory,
            timeout=30,
        )
        if resolved.splitlines() != [ancestor, head]:
            raise ValueError("The PR revision moved during fetch. Request a new review.")

        async def diff(renames):
            return await runner(
                [
                    *git,
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    renames,
                    "--submodule=short",
                    ancestor,
                    head,
                    "--",
                ],
                # Read binary attributes from the verified head without enabling external drivers.
                env={**isolated, "GIT_ATTR_SOURCE": head},
                cwd=directory,
                timeout=180,
                stdout_limit=MAX_DIFF_BYTES,
            )

        renames = "--find-renames"
        patch = await diff(renames)
        stats = _diff_stats(patch)
        # Providers can classify the same changes as a rename or as an add/delete.
        # Apply the same binary verification to the one alternate representation.
        if stats is not None and stats[0] != revision.files:
            if "\nrename from " in patch:
                renames = "--no-renames"
            elif "\nnew file mode " in patch and "\ndeleted file mode " in patch:
                renames = "--find-renames=25%"
            else:
                raise ValueError(_INCOMPLETE)
            patch = await diff(renames)
            stats = _diff_stats(patch)
        if stats is None or stats[0] != revision.files:
            raise ValueError(_INCOMPLETE)
        if stats[1:3] != (revision.additions, revision.deletions):
            if not stats[3]:
                raise ValueError(_INCOMPLETE)
            await _verify_binary_deficit(
                git, ancestor, head, stats, revision, isolated, directory, runner, renames
            )
        return patch


async def fetch_diff(job, args, env, revision, *, runner):
    """Caller verifies the pinned revision before and after this read."""
    base, head = revision.base, revision.head
    github = job["github"]
    if not (
        re.fullmatch(r"[a-zA-Z0-9_-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", github)
        and type(job.get("number")) is int
        and 1 <= job["number"] <= 999_999_999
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
        return await _git_diff(github, job["number"], revision, env, runner)
    except RuntimeError as exc:
        if "exceeded the output limit" in str(exc):
            limit = MAX_DIFF_BYTES // (1024 * 1024)
            raise ValueError(f"PR diff exceeded the {limit} MiB input limit. Review manually.") from None
        raise RuntimeError("Could not read the pinned PR diff") from None
