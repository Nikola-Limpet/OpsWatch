"""Print the minimal pinned relay requirements from a frozen Linux Python 3.12 dev environment."""

import platform
import sys
import tomllib
from importlib.metadata import distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def pins():
    if (
        sys.platform != "linux"
        or sys.version_info[:2] != (3, 12)
        or platform.python_implementation() != "CPython"
    ):
        raise SystemExit("Generate the relay lock with CPython 3.12 on Linux.")
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked = {(canonicalize_name(row["name"]), row["version"]) for row in lock["package"]}
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    direct = {canonicalize_name(req.name): req for req in map(Requirement, project["dependencies"])}
    # Only the relay's direct dependencies and active extras belong in the deployment.
    pending = [(direct[name], "") for name in ("fastapi", "httpx", "psycopg")]
    resolved, visited = {}, set()
    while pending:
        req, extra = pending.pop()
        if req.marker and not req.marker.evaluate({"extra": extra}):
            continue
        name = canonicalize_name(req.name)
        package = distribution(name)
        if req.url or package.version not in req.specifier or (name, package.version) not in locked:
            raise SystemExit(f"Run uv sync --frozen --group dev before exporting {name}.")
        resolved[name] = package.version
        for option in {""} | set(req.extras):
            if (name, option) not in visited:
                visited.add((name, option))
                pending.extend((Requirement(child), option) for child in package.requires or ())
    return "".join(f"{name}=={version}\n" for name, version in sorted(resolved.items()))


if __name__ == "__main__":
    print(pins(), end="")
