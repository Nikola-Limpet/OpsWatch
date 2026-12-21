"""Read-only, network-isolated repository checks. Updating public advisories is a separate action."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .process import run
from .scan_report import MAX_DB_AGE, summarize
from .scan_tree import fetch_repository, is_full_object_id, materialize
from .storage import retry_write

_FLAGS = ["--config=", "--no-progress", "--disable-telemetry", "--skip-version-check", "--timeout=4m"]


class ScanFailure(Exception):
    """A fixed public error. Never expose subprocess diagnostics or raw report data."""


def _trivy():
    binary = Path(sys.executable).with_name("trivy")
    if binary.is_file() and os.access(binary, os.X_OK):
        return str(binary)
    found = shutil.which("trivy")
    if not found or not Path(found).is_absolute():
        raise ScanFailure("Install a trusted static Trivy binary on the review worker.")
    return found


def _cache():
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    if not root.is_absolute():
        raise ScanFailure("Configure an absolute cache directory.")
    return root / "opswatch" / "trivy"


def database_updated():
    directory = _cache() / "db"
    try:
        metadata = json.loads((directory / "metadata.json").read_text())
        when = datetime.fromisoformat(metadata["UpdatedAt"])
        if metadata["Version"] == 2 and when.tzinfo and (directory / "trivy.db").stat().st_size:
            return when.timestamp()
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return None


def advisory_snapshot():
    """A worker can have a different cache directory from the dashboard or CLI."""
    try:
        updated = database_updated()
    except ScanFailure:
        return {"status": "unavailable", "updated_at": None}
    return advisory_age(updated, time.time())


def advisory_age(updated, now):
    if updated is None:
        return {"status": "missing", "updated_at": None}
    current = -300 <= now - updated <= MAX_DB_AGE
    return {"status": "current" if current else "stale", "updated_at": updated}


def advisory_status():
    return advisory_snapshot()["status"]


async def refresh_if_needed():
    if advisory_status() != "current":
        await update_database()
        if advisory_status() != "current":
            raise ScanFailure("Advisory data is still missing or stale. Check the clock and cache.")


def scan_requirements():
    """Check local prerequisites without running a scanner or reading any repository."""
    checks = {
        tool: "installed" if shutil.which(tool, path=os.defpath) else "missing"
        for tool in ("bwrap", "prlimit")
    }
    try:
        _trivy()
        checks["trivy"] = "installed"
    except ScanFailure:
        checks["trivy"] = "missing"
    try:
        updated = database_updated()
        if updated and -300 <= time.time() - updated <= MAX_DB_AGE:
            checks["scan-db"] = f"updated {datetime.fromtimestamp(updated, UTC).isoformat()}"
        else:
            checks["scan-db"] = "missing or stale · run opswatch scan-db"
    except ScanFailure as exc:
        checks["scan-db"] = str(exc)
    return checks


async def update_database():
    # No checkout, Docker configuration, private registry settings or tokens in this process.
    try:
        with tempfile.TemporaryDirectory(prefix="opswatch-advisories-") as directory:
            await run(
                [_trivy(), "image", *_FLAGS, "--download-db-only", "--cache-dir", str(_cache())],
                cwd=directory,
                env={"HOME": directory, "PATH": "/nonexistent"},
                timeout=260,
                failure_summary=lambda _: "",
            )
        if updated := database_updated():
            return updated
    except (OSError, RuntimeError, TimeoutError):
        pass
    raise ScanFailure("Could not refresh the Trivy advisory database. Check the network and cache.")


def _sandbox(source, updated):
    sandbox = shutil.which("bwrap", path=os.defpath)
    if not sandbox:
        raise ScanFailure("Install Bubblewrap on the Linux review worker to isolate repository scans.")
    # Trivy sees a read-only tree, the advisory DB and an empty temporary home. It cannot
    # use project-controlled configuration, host tools, private files or the network.
    command = [
        sandbox,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--setenv",
        "HOME",
        "/work",
        "--setenv",
        "TMPDIR",
        "/work",
        "--setenv",
        "GOMEMLIMIT",
        "768MiB",
        "--setenv",
        "GOMAXPROCS",
        "2",
        "--ro-bind",
        _trivy(),
        "/trivy",
        "--ro-bind",
        str(source),
        "/source",
        "--size",
        str(256 * 1024**2),
        "--tmpfs",
        "/work",
        "--dev",
        "/dev",
        "--chdir",
        "/work",
    ]
    if updated is not None:
        command.extend(["--ro-bind", str(_cache() / "db"), "/cache/db"])
    return [
        *command,
        "/trivy",
        "fs",
        *_FLAGS,
        "--offline-scan",
        "--skip-db-update",
        "--skip-java-db-update",
        "--skip-check-update",
        "--skip-vex-repo-update",
        "--secret-config=",
        "--ignorefile=",
        "--cache-dir=/cache",
        "--include-dev-deps",
        "--list-all-pkgs",
        "--parallel=2",
        "--format=json",
        "--scanners=secret,misconfig" + (",vuln" if updated is not None else ""),
        "/source",
    ]


async def inspect_tree(tree, source):
    if not tree.paths:
        raise ScanFailure("No regular files were available for scanning at this revision.")
    updated = database_updated()
    try:
        raw = await run(
            _sandbox(source, updated),
            env={},
            cwd=source.parent,
            timeout=260,
            stdout_limit=32 * 1024**2,
            failure_summary=lambda _: "",
        )
    except (RuntimeError, OSError, TimeoutError):
        raise ScanFailure(
            "The isolated scan failed or exceeded its limits. Check Bubblewrap, Trivy and opswatch scan-db."
        ) from None
    try:
        return await asyncio.to_thread(lambda: summarize(json.loads(raw), tree, source, updated))
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError, OSError):
        raise ScanFailure("The scanner returned an incomplete or unsupported report.") from None


async def scan_repository(path: Path | None = None, *, github=None, base="", authorize=None, commit=None):
    if commit is not None and (github or not is_full_object_id(commit)):
        raise ScanFailure("Supply a full commit SHA from a local Git repository.")
    with tempfile.TemporaryDirectory(prefix="opswatch-scan-") as directory:
        source = Path(directory) / "source"
        try:
            async with asyncio.timeout(300):
                ref = commit or "HEAD"
                if github:
                    path = Path(directory) / "objects"
                    path.mkdir()
                    ref = await fetch_repository(github, base, path)
                if path is None:
                    raise ValueError
                tree = await materialize(path, source, ref)
        except (ValueError, OSError, RuntimeError, TimeoutError):
            if commit is not None:
                raise ScanFailure(
                    "Could not read the requested commit. Check that the full commit is present locally "
                    "and the repository is within scan limits."
                ) from None
            raise ScanFailure(
                "Could not read the committed Git tree. Check access and scan size limits."
            ) from None
        if authorize:
            await retry_write(lambda: authorize(tree.revision))
        return await inspect_tree(tree, source)


def _text(report):
    lines = [
        f"Repository scan · {report['status']} · {report['head_sha']}",
        f"{report['files'] - report['omitted_files']} of {report['files']} tracked entries submitted · "
        f"{report['binary_files']} binary · {report['configs']} configuration targets",
        f"{report['packages']} package entries · {report['checked_manifests']} of "
        f"{report['manifests']} dependency inputs returned versions",
    ]
    if report.get("checked_assets"):
        lines.append(f"{report['checked_assets']} image and font files checked for header, size and Git mode")
    if updated := report["database_updated"]:
        lines.append(f"Advisory database · {datetime.fromtimestamp(updated, UTC).isoformat()}")
    for inventory in report["inventory"]:
        lines.append(f"  {inventory['path']} · {inventory['packages']} packages")
    lines.extend(report["warnings"])
    for path in report["unresolved_paths"]:
        lines.append(f"  Check dependency versions in {path}")
    lines.append(f"{report['finding_count']} {'finding' if report['finding_count'] == 1 else 'findings'}")
    for item in report["findings"]:
        location = item["path"] + (f":{item['line']}" if item["line"] else "")
        if item["kind"] == "dependency":
            fix = f"Fixed in {item['fixed']}" if item["fixed"] else "No fix version reported"
            detail = f"{item['package']} {item['installed']} · {fix}"
        else:
            detail = item["title"]
        lines.append(f"[{item['severity']}] {item['rule']} · {location} · {detail}")
    if report["finding_count"] > len(report["findings"]):
        lines.append(f"Showing the first {len(report['findings'])} findings by severity.")
    return "\n".join(lines)


async def scan_command(args):
    try:
        if args.command == "scan-db":
            updated = await update_database()
            print(f"Advisory database · {datetime.fromtimestamp(updated, UTC).isoformat()}")
            return 0
        commit = args.commit.lower() if args.commit is not None else None
        if commit is not None and not is_full_object_id(commit):
            raise ScanFailure("Supply a full commit SHA from a local Git repository.")
        if args.refresh_db:
            await refresh_if_needed()
        report = await scan_repository(args.path or Path.cwd(), commit=commit)
        print(json.dumps(report, indent=2) if args.json else _text(report))
        if report["status"] == "partial":
            return 2
        return int(bool(report["finding_count"]))
    except (ScanFailure, OSError) as error:
        message = str(error) if isinstance(error, ScanFailure) else "Could not prepare the local scan."
        print(json.dumps({"status": "failed", "error": message}) if getattr(args, "json", False) else message)
        return 2
