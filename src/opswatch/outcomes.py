"""Read-only, local comparisons of review work. Never query prompts or stored findings."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from contextlib import closing
from math import ceil
from pathlib import Path
from statistics import median

from .review_metrics import parse_metrics

_FINISHED = {"passed", "partial", "changes_requested"}
_LIMIT = 10000


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")} if db else set()


def _counts(db, table, start, end, *, timestamp="created"):
    if not {timestamp, "status"} <= _columns(db, table):
        return Counter()
    return Counter(
        dict(
            db.execute(
                f"SELECT status,count(*) FROM {table} WHERE {timestamp}>? AND {timestamp}<=? GROUP BY status",
                (start, end),
            )
        )
    )


def _percentiles(measurements):
    if not measurements:
        return None, None
    measurements.sort()
    return median(measurements), measurements[ceil(len(measurements) * 0.95) - 1]


def _review_rows(db, start, end):
    columns = _columns(db, "pr_reviews")
    if not {"id", "status", "created"} <= columns:
        return []
    metrics = "substr(metrics,1,2049)" if "metrics" in columns else "NULL"
    delivery = "comment_status" if "comment_status" in columns else "NULL"
    limited = "NULL"
    if "review_progress" in columns:
        limited = (
            "CASE WHEN json_valid(review_progress) THEN "
            "json_extract(review_progress,'$.omitted_files')>0 OR "
            "json_extract(review_progress,'$.masked_lines')>0 END"
        )
    return db.execute(
        f"SELECT status,{metrics},{delivery},{limited} FROM pr_reviews "
        "WHERE created>? AND created<=? ORDER BY id DESC LIMIT ?",
        (start, end, _LIMIT + 1),
    )


def _reviews(db, start, end):
    counts = Counter()
    elapsed = []
    to_findings = []
    truncated = False
    for status, raw, delivery, limited in _review_rows(db, start, end):
        if counts["total"] >= _LIMIT:
            truncated = True
            break
        counts["total"] += 1
        counts["finished"] += status in _FINISHED
        counts["with_findings"] += status == "changes_requested"
        counts["limited"] += status in _FINISHED and (status == "partial" or bool(limited))
        counts["stopped"] += status in ("blocked", "interrupted")
        counts["failed_delivery"] += delivery == "failed"
        if status in ("queued", "reviewing") or not (values := parse_metrics(raw)):
            continue
        counts["measured"] += 1
        for key in ("calls", "batches", "citation_retries", "citation_successes", "over_budget"):
            counts[key] += values[key]
        if status in _FINISHED:
            elapsed.append(values["elapsed_ms"])
        if "prompt_bytes" in values:
            counts["prompt_bytes"] += values["prompt_bytes"]
            counts["sized"] += 1
        if status == "changes_requested" and "to_findings_ms" in values:
            to_findings.append(values["to_findings_ms"])
    mid, p95 = _percentiles(elapsed)
    findings_mid, findings_p95 = _percentiles(to_findings)
    return {
        **{
            k: counts[k]
            for k in (
                "total",
                "finished",
                "with_findings",
                "limited",
                "stopped",
                "failed_delivery",
                "measured",
                "calls",
                "batches",
                "citation_retries",
                "citation_successes",
                "over_budget",
                "prompt_bytes",
                "sized",
            )
        },
        "timed": len(elapsed),
        "median_ms": mid,
        "p95_ms": p95,
        "timed_findings": len(to_findings),
        "median_to_findings_ms": findings_mid,
        "p95_to_findings_ms": findings_p95,
        "truncated": truncated,
    }


def _ratings(db, start, end):
    counts = Counter()
    if {"updated", "decision"} <= _columns(db, "finding_feedback"):
        counts.update(
            dict(
                db.execute(
                    "SELECT decision,count(*) FROM finding_feedback "
                    "WHERE updated>? AND updated<=? GROUP BY decision",
                    (start, end),
                )
            )
        )
    return {"confirmed": counts["confirmed"], "false_positive": counts["false_positive"]}


def _verification(db, start, end):
    # A merge alone is not evidence of deployment or recovery. Join the current saved
    # assessment back to its request, even when the environment was checked later.
    if not {"id", "created", "status"} <= _columns(db, "repair_jobs") or not {
        "repair_id",
        "status",
    } <= _columns(db, "repair_verifications"):
        return None
    counts = Counter(
        dict(
            db.execute(
                "SELECT v.status, count(*) FROM repair_jobs r JOIN repair_verifications v "
                "ON v.repair_id=printf('RF-%04d',r.id) "
                "WHERE r.status='merged' AND r.created>? AND r.created<=? GROUP BY v.status",
                (start, end),
            )
        )
    )
    return {
        "tracked": counts.total(),
        "verified": counts["verified"],
        "recurred": counts["recurred"],
        "rolled_back": counts["rolled_back"],
    }


def _period(db, start, end):
    repairs = _counts(db, "repair_jobs", start, end)
    fixes = _counts(db, "review_fixes", start, end)
    # Scan history has an update timestamp only, and the worker trims old results.
    scans = _counts(db, "repository_scans", start, end, timestamp="updated")
    return {
        "from": start,
        "through": end,
        "reviews": _reviews(db, start, end),
        "ratings": _ratings(db, start, end),
        "repairs": {"total": repairs.total(), "merged": repairs["merged"]},
        "verification": _verification(db, start, end),
        "fixes": {"total": fixes.total(), "pushed": fixes["pushed"]},
        "scans": {
            "complete": scans["complete"],
            "partial": scans["partial"],
            "stopped": scans["failed"] + scans["interrupted"],
        },
    }


def outcomes(config, days=7):
    if days not in (7, 30):
        raise ValueError("Choose a 7 or 30 day window.")
    database = Path(config.data_dir).resolve() / "opswatch.sqlite3"
    end = time.time()
    span = days * 86400

    def report(db):
        return {
            "days": days,
            "current": _period(db, end - span, end),
            "previous": _period(db, end - 2 * span, end - span),
        }

    if not database.exists():
        return report(None)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        return report(db)


def outcomes_text(report):
    def duration(value):
        return "unmeasured" if value is None else f"{value / 1000:.2f}s"

    lines = ["Local outcomes · retained history"]
    for key, label in (("current", "Last"), ("previous", "Previous")):
        period = report[key]
        reviews, ratings = period["reviews"], period["ratings"]
        scans, fixes, repairs = period["scans"], period["fixes"], period["repairs"]
        verification = period["verification"]
        lines += [
            f"{label} {report['days']} days",
            f"  Reviews   {reviews['finished']} of {reviews['total']} finished · {reviews['limited']} limited"
            f" · {reviews['stopped']} stopped · {reviews['failed_delivery']} delivery failures",
            f"  Runtime   median {duration(reviews['median_ms'])} · p95 {duration(reviews['p95_ms'])}"
            f" · {reviews['timed']} timed completions",
            f"  Request to findings   median {duration(reviews['median_to_findings_ms'])}"
            f" · p95 {duration(reviews['p95_to_findings_ms'])} · {reviews['timed_findings']} timed reviews",
            f"  Prompt input   {reviews['prompt_bytes']:,} bytes across {reviews['sized']} measured jobs",
            f"  Calls     {reviews['calls']} across {reviews['measured']} measured jobs"
            f" · {reviews['citation_successes']}/{reviews['citation_retries']} citations corrected"
            f" · {reviews['over_budget']} over budget",
            f"  Ratings   {ratings['confirmed']} confirmed · {ratings['false_positive']} false positives",
            f"  Scans     {scans['complete']} complete · {scans['partial']} partial"
            f" · {scans['stopped']} stopped",
            f"  Changes   {repairs['merged']}/{repairs['total']} repairs merged"
            f" · {fixes['pushed']}/{fixes['total']} review fixes pushed",
        ]
        if verification is not None:
            lines.append(
                f"  Recovery  {verification['verified']} verified out of {repairs['merged']} merged"
                f" · {verification['recurred']} recurred · {verification['rolled_back']} rolled back"
                f" · {verification['tracked']} tracked"
            )
        else:
            lines.append("  Recovery  no deployment verification history")
        if reviews["truncated"]:
            lines.append(f"  Review counts cover only the latest {_LIMIT:,} requests in this window.")
    return "\n".join(lines)
