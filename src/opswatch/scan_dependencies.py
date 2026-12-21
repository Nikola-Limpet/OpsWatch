"""Identify lockfiles and workspace members before trusting a package inventory."""

from __future__ import annotations

import json
import re
import tomllib
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

import yaml

_LOCKS = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
    "pylock.toml",
    "Cargo.lock",
    "composer.lock",
    "Gemfile.lock",
    "gems.locked",
    "go.mod",
    "packages.lock.json",
    "packages.config",
    "pubspec.lock",
    "mix.lock",
    "gradle.lockfile",
    "pom.xml",
    "Package.resolved",
    "Podfile.lock",
    "conan.lock",
    "renv.lock",
}
_MANIFESTS = {
    "package.json": {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
    },
    "pyproject.toml": {"uv.lock", "poetry.lock", "pdm.lock", "pylock.toml", "requirements.txt"},
    "Pipfile": {"Pipfile.lock"},
    "Cargo.toml": {"Cargo.lock"},
    "composer.json": {"composer.lock"},
    "Gemfile": {"Gemfile.lock", "gems.locked"},
    "pubspec.yaml": {"pubspec.lock"},
    "mix.exs": {"mix.lock"},
    "build.gradle": {"gradle.lockfile"},
    "build.gradle.kts": {"gradle.lockfile"},
    "Package.swift": {"Package.resolved"},
    "Podfile": {"Podfile.lock"},
}
_REQUIREMENTS = re.compile(
    r"(?:requirements[\w.-]*\.(?:txt|in)|(?:.*/)?requirements/[^/]+\.(?:txt|in))", re.I
)
_PIN = re.compile(r"^[\w.-]+(?:\[[\w.,-]+\])?\s*==\s*[\w.+!-]+(?=\s|;|$)")


def _pnpm_importers(lock):
    """Read importer keys only. The rest of a pnpm lockfile can be very large."""
    importers, depth, reading, key = set(), 0, False, None
    with lock.open("rb") as stream:
        for event in yaml.parse(stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
            if isinstance(event, yaml.events.CollectionStartEvent):
                if depth == 1:
                    reading = key == "importers" and isinstance(event, yaml.MappingStartEvent)
                depth += 1
                key = None
            elif isinstance(event, yaml.events.CollectionEndEvent):
                if depth == 2 and reading:
                    return importers
                depth -= 1
                key = None
            elif isinstance(event, yaml.ScalarEvent):
                if reading and depth == 2 and key is None:
                    importers.add(event.value)
                key = event.value if key is None else None
            elif isinstance(event, yaml.AliasEvent):
                return set()
    return set()


def _cargo_members(lock):
    workspace = tomllib.loads(lock.with_name("Cargo.toml").read_text())["workspace"]
    packages = tomllib.loads(lock.read_text())["package"]
    names = {p["name"] for p in packages if "source" not in p}
    patterns = workspace["members"], workspace.get("exclude", [])
    if not all(isinstance(group, list) and all(isinstance(x, str) for x in group) for group in patterns):
        return None
    return names, *patterns


def _cargo_matches(membership, relative, file):
    if not membership:
        return False
    names, included, excluded = membership

    def matches(pattern):
        path = PurePosixPath(pattern)
        return len(relative.parts) == len(path.parts) and all(
            fnmatchcase(part, glob) for part, glob in zip(relative.parts, path.parts, strict=True)
        )

    if any(map(matches, excluded)) or not any(map(matches, included)):
        return False
    try:
        return tomllib.loads(file.read_text())["package"]["name"] in names
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def _workspace_members(lock):
    """Only credit explicit members of an ancestor lock, never every package under it."""
    try:
        if lock.name == "pnpm-lock.yaml":
            return _pnpm_importers(lock)
        if lock.name == "Cargo.lock":
            return _cargo_members(lock)
        if lock.name == "package-lock.json":
            packages = json.loads(lock.read_bytes())["packages"]
            return {name for name in packages.keys() if name and "node_modules" not in name.split("/")}
        with lock.open("rb") as stream:
            packages = tomllib.load(stream)["package"]
        return {
            row["source"][key]
            for row in packages
            for key in ("editable", "virtual")
            if key in row.get("source", {}) and isinstance(row["source"][key], str)
        }
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RecursionError,
        FileNotFoundError,
        yaml.YAMLError,
    ):
        return set()


def _shared_lock(source, paths, file, members):
    candidates = {
        "package.json": ("package-lock.json", "pnpm-lock.yaml"),
        "pyproject.toml": ("uv.lock",),
        "Cargo.toml": ("Cargo.lock",),
    }.get(file.name)
    if not candidates:
        return False
    for parent in file.parents[1:]:
        relative = file.parent.relative_to(parent)
        for name in candidates:
            lock = str(parent / name)
            if lock not in paths:
                continue
            if lock not in members:
                members[lock] = _workspace_members(source / lock)
            if name == "Cargo.lock":
                if _cargo_matches(members[lock], relative, source / file):
                    return True
            elif str(relative) in members[lock]:
                return True
    return False


def dependency_inputs(source, paths):
    expected, unresolved = set(), set()
    members = {}
    for path in paths:
        file = PurePosixPath(path)
        if file.name in _LOCKS or file.name.endswith((".deps.json", ".lock.json")):
            expected.add(path)
        elif _REQUIREMENTS.fullmatch(file.name) or _REQUIREMENTS.fullmatch(path):
            expected.add(path)
            # A scanner can return the pinned subset and silently drop the rest.
            with (source / path).open(errors="replace") as lines:
                if any(
                    line and not line.startswith(("#", "--hash=")) and not _PIN.match(line)
                    for line in map(str.strip, lines)
                ):
                    unresolved.add(path)
        elif file.name in _MANIFESTS or file.suffix in {".csproj", ".fsproj"}:
            locks = _MANIFESTS.get(file.name, {"packages.lock.json"})
            if any(str(file.parent / lock) in paths for lock in locks):
                continue
            if not _shared_lock(source, paths, file, members):
                expected.add(path)
                unresolved.add(path)
    return expected, unresolved
