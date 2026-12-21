"""Persist a pending verification even while another process owns the SQLite writer."""

import fcntl
import logging
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

_CHECK = "verification-check.pending"
_MONITOR = "verification-monitor.pending"
_GRACE = 120
_log = logging.getLogger("opswatch")


class _Marker(NamedTuple):
    inode: int
    changed_ns: int
    since_ns: int


@contextmanager
def _locked(directory):
    # A one-shot check and the daemon may overlap. Hold this only during
    # marker replacement or removal, never during database I/O or retries.
    path = directory / "verification.lock"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _pending(directory):
    markers = {}
    for name in (_CHECK, _MONITOR):
        path = directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Invalid verification marker")
        markers[name] = _Marker(info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
    return markers


def pending_verification(directory: Path):
    try:
        return _pending(directory)
    except OSError:
        _log.warning("Could not read the verification delay. Check data directory permissions.")
        return {}


def defer_verification(directory: Path, *, one_shot: bool):
    # Empty, private files contain no target or incident identifiers. Preserve
    # the first failure time, but replace the file to distinguish a new delay.
    name = _CHECK if one_shot else _MONITOR
    try:
        with _locked(directory), tempfile.NamedTemporaryFile(dir=directory, delete=False) as marker:
            temporary = Path(marker.name)
            try:
                if previous := _pending(directory).get(name):
                    os.utime(temporary, ns=(previous.since_ns, previous.since_ns))
                os.replace(temporary, directory / name)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        _log.warning("Could not save the verification delay. Check data directory permissions.")


def clear_verified(directory: Path, before: dict):
    """Only acknowledge delays observed before a successful full reconciliation."""
    if not before:
        return
    try:
        with _locked(directory):
            current = _pending(directory)
            for name, version in before.items():
                if current.get(name) == version:
                    (directory / name).unlink()
    except OSError:
        _log.warning("Could not clear the verification delay. Check data directory permissions.")


def verification_problem(directory: Path, now: float):
    try:
        markers = _pending(directory)
    except OSError:
        return {"check": "verification", "status": "unknown"}
    if not markers:
        return None
    elapsed = now - min(version.since_ns for version in markers.values()) / 1e9
    if _CHECK in markers or elapsed >= _GRACE or elapsed < 0:
        return {"check": "verification", "status": "deferred", "seconds": max(0, int(elapsed))}
    return None


def verification_snapshot(directory: Path, now: float):
    """Report only delay state and age. An unreadable marker is not an all-clear."""
    issue = verification_problem(directory, now)
    if not issue:
        return {"verification_deferred": False}
    if issue["status"] == "unknown":
        return {"verification_deferred": None}
    return {"verification_deferred": True, "verification_delay_seconds": issue["seconds"]}
