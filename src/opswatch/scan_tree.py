"""Materialize regular blobs at a single commit without checkout, filters or archive attributes."""

from __future__ import annotations

import asyncio
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .process import run
from .repairs import GITHUB_GIT, _github_environment, repair_environment
from .scan_assets import AssetChecks

MAX_FILES = 50_000
MAX_FILE = 16 * 1024**2
MAX_TREE = 512 * 1024**2
_OBJECT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GIT = ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
_LOCAL = {
    "PATH": os.defpath,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_NO_LAZY_FETCH": "1",
}


@dataclass
class Tree:
    revision: str
    files: int
    paths: set[str] = field(default_factory=set)
    binary: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    assets: AssetChecks = field(default_factory=AssetChecks)

    @property
    def omitted(self):
        return self.files - len(self.paths)


def is_full_object_id(value: str) -> bool:
    return bool(_OBJECT.fullmatch(value))


async def fetch_repository(github: str, base: str, directory: Path) -> str:
    """Only the fetch process receives GitHub credentials. No PR or browser-provided ref."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", github) or (
        base and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", base) or ".." in base)
    ):
        raise ValueError("Invalid scan destination.")
    await run([*_GIT, "init", "--bare", "--template="], cwd=directory, env=_LOCAL, timeout=20)
    env = {**_LOCAL, **_github_environment(repair_environment()), "GIT_ALLOW_PROTOCOL": "https"}
    # Keep even a highly compressed repository from creating an unbounded pack on this machine.
    await run(
        [
            "prlimit",
            f"--fsize={MAX_TREE}",
            "--",
            *GITHUB_GIT,
            "-c",
            "http.followRedirects=false",
            "-c",
            "fetch.unpackLimit=1",
            "fetch",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            f"https://github.com/{github}.git",
            f"refs/heads/{base}" if base else "HEAD",
        ],
        cwd=directory,
        env=env,
        timeout=180,
    )
    return "FETCH_HEAD"


def _safe_path(name):
    return (
        len(name) <= 2048
        and all(part not in {"", ".", ".."} and part.casefold() != ".git" for part in name.split("/"))
        and "\\" not in name
        and name.isprintable()
    )


def _write_blobs(tree, output, batch, raw):
    offset = 0
    for sha, name, size, executable in batch:
        end = raw.index(b"\n", offset)
        if raw[offset:end] != f"{sha} blob {size}".encode():
            raise ValueError("Could not verify a repository object.")
        start = end + 1
        offset = start + size + 1
        if raw[offset - 1 : offset] != b"\n":
            raise ValueError("Incomplete repository object.")
        content = raw[start : offset - 1]
        if content.startswith(b"version https://git-lfs.github.com/spec/v1"):
            tree.skipped["Git LFS pointers"] += 1
            continue
        tree.assets.inspect(name, executable, content)
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(content)
        tree.paths.add(name)
        tree.binary += b"\0" in content[:8192]
    if offset != len(raw):
        raise ValueError("Unexpected repository data.")


async def materialize(repository: Path, output: Path, ref: str = "HEAD") -> Tree:
    pinned = ref not in {"HEAD", "FETCH_HEAD"}
    if pinned and not is_full_object_id(ref):
        raise ValueError("Unknown scan revision.")
    revision = (
        await run([*_GIT, "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repository, env=_LOCAL)
    ).strip()
    # An annotated tag's object ID can resolve to a different commit. Never
    # substitute another object or a matching branch for the requested commit.
    if not is_full_object_id(revision) or (pinned and revision != ref):
        raise ValueError("Missing scan revision.")
    listing = await run(
        [*_GIT, "ls-tree", "--full-tree", "-rlz", revision],
        cwd=repository,
        env=_LOCAL,
        binary=True,
        stdout_limit=16 * 1024**2,
    )
    if not listing.endswith(b"\0"):
        raise ValueError("Missing repository tree.")
    entries = listing[:-1].split(b"\0")
    tree = Tree(revision, len(entries))
    if len(entries) > MAX_FILES:
        tree.skipped["entry limit"] = len(entries) - MAX_FILES
    output.mkdir(mode=0o700)
    batch, size = [], 0

    async def flush():
        raw = await run(
            [*_GIT, "cat-file", "--batch"],
            cwd=repository,
            env=_LOCAL,
            binary=True,
            stdin="".join(f"{item[0]}\n" for item in batch),
            stdout_limit=sum(item[2] + 100 for item in batch),
        )
        await asyncio.to_thread(_write_blobs, tree, output, batch, raw)
        batch.clear()

    used = 0
    for entry in entries[:MAX_FILES]:
        meta, raw_path = entry.split(b"\t", 1)
        mode, kind, sha, length = meta.decode("ascii").split()
        if mode not in {"100644", "100755"} or kind != "blob":
            tree.skipped[{"120000": "symlinks", "160000": "submodules"}.get(mode, "special files")] += 1
            continue  # symlinks and submodules are never followed
        try:
            name = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            tree.skipped["unsupported paths"] += 1
            continue
        length = int(length)
        if not _OBJECT.fullmatch(sha) or not _safe_path(name):
            tree.skipped["unsupported paths"] += 1
            continue
        if not 0 <= length <= MAX_FILE or used + length > MAX_TREE:
            tree.skipped["size limits"] += 1
            if length > MAX_FILE:
                tree.assets.inspect(name, mode == "100755", None)
            continue
        if batch and (size + length > MAX_FILE or len(batch) >= 512):
            await flush()
            size = 0
        batch.append((sha, name, length, mode == "100755"))
        size += length
        used += length
    if batch:
        await flush()
    return tree
