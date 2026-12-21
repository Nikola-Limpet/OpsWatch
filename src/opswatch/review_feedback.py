"""Operator assessments stay in the local workspace and never change a review verdict."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .review_report import split_finding
from .reviews import review_snapshot

_CHOICES = (None, "confirmed", "false_positive")


def valid_assessment(body):
    return (
        isinstance(body, dict)
        and body.keys() == {"id", "previous", "decision"}
        and isinstance(body["id"], str)
        and re.fullmatch(r"[a-f0-9]{64}", body["id"]) is not None
        and body["previous"] in _CHOICES
        and body["decision"] in _CHOICES
    )


def _finding_id(job, report, index, finding):
    # Exact repeats across roles share a decision. Redaction can make two different issues look alike.
    _, _, detail = split_finding(finding)
    identity = [job["id"], job["pr_url"], job["head_sha"], detail]
    if "[redacted]" in detail or "[omitted]" in detail:
        identity.extend([report["role"], index])
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _eligible(job):
    return (
        job["status"] == "changes_requested"
        and not job.get("superseded")
        and isinstance(job.get("head_sha"), str)
        and re.fullmatch(r"[a-f0-9]{40}", job["head_sha"])
    )


def _assessments(jobs):
    for job in jobs:
        if not _eligible(job):
            continue
        for report in job["reviews"]:
            findings = report.get("findings")
            if report.get("role") not in ("bugs", "quality") or not isinstance(findings, list):
                continue
            if not all(isinstance(item, str) for item in findings):
                continue
            report["assessments"] = [
                {"id": _finding_id(job, report, index, item), "decision": None}
                for index, item in enumerate(findings)
            ]
            for item in report["assessments"]:
                yield job, item


def attach_assessments(db, jobs):
    entries = list(_assessments(jobs))
    if not entries or not db.execute("PRAGMA table_info(finding_feedback)").fetchone():
        return entries
    keys = [item["id"] for _, item in entries]
    decisions = dict(
        db.execute(
            "SELECT finding,decision FROM finding_feedback WHERE finding IN (SELECT value FROM json_each(?))",
            (json.dumps(keys),),
        )
    )
    for _, entry in entries:
        decision = decisions.get(entry["id"])
        if decision in _CHOICES:
            entry["decision"] = decision
    return entries


def save_assessment(config, body):
    if not valid_assessment(body):
        raise ValueError("Invalid assessment")
    database = Path(config.data_dir).resolve() / "opswatch.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        # Validate the finding, active revision and current repository scope under the same write lock.
        jobs = review_snapshot(config, db)["pr_reviews"]
        for job, entry in attach_assessments(db, jobs):
            if entry["id"] == body["id"]:
                return _record(db, job, entry, body)
        return False


def _record(db, job, entry, body):
    decision = body["decision"]
    if entry["decision"] == decision:
        return True
    if entry["decision"] != body["previous"]:
        return False
    if decision is None:
        db.execute("DELETE FROM finding_feedback WHERE finding=?", (entry["id"],))
        return True
    db.execute(
        "CREATE TABLE IF NOT EXISTS finding_feedback (finding TEXT PRIMARY KEY, review_id INTEGER NOT NULL,"
        "decision TEXT NOT NULL CHECK(decision IN ('confirmed','false_positive')), updated REAL NOT NULL)"
    )
    db.execute(
        "INSERT INTO finding_feedback(finding,review_id,decision,updated) VALUES (?,?,?,?) "
        "ON CONFLICT(finding) DO UPDATE SET decision=excluded.decision,updated=excluded.updated",
        (entry["id"], int(job["id"][3:]), decision, time.time()),
    )
    return True
