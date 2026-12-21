"""Read-only, local comparisons of review work. Never query prompts or stored findings."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from math import ceil
from pathlib import Path
from statistics import median

_FIELDS = ("elapsed_ms", "calls", "batches", "citation_retries", "citation_successes", "over_budget")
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


def _parse_metrics(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        return None
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(values, dict) or not all(
        type(values.get(k)) is int and 0 <= values[k] <= 2**31 - 1 for k in _FIELDS
    ):
        return None
    if not values["citation_successes"] <= values["citation_retries"] <= 1 or values["over_budget"] > 1:
        return None
    return values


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
        if status in ("queued", "reviewing") or not (values := _parse_metrics(raw)):
            continue
        counts["measured"] += 1
        for key in ("calls", "batches", "citation_retries", "citation_successes", "over_budget"):
            counts[key] += values[key]
        if status in _FINISHED:
            elapsed.append(values["elapsed_ms"])
    elapsed.sort()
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
            )
        },
        "timed": len(elapsed),
        "median_ms": median(elapsed) if elapsed else None,
        "p95_ms": elapsed[ceil(len(elapsed) * 0.95) - 1] if elapsed else None,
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
        lines += [
            f"{label} {report['days']} days",
            f"  Reviews   {reviews['finished']} of {reviews['total']} finished · {reviews['limited']} limited"
            f" · {reviews['stopped']} stopped · {reviews['failed_delivery']} delivery failures",
            f"  Runtime   median {duration(reviews['median_ms'])} · p95 {duration(reviews['p95_ms'])}"
            f" · {reviews['timed']} timed completions",
            f"  Calls     {reviews['calls']} across {reviews['measured']} measured jobs"
            f" · {reviews['citation_successes']}/{reviews['citation_retries']} citations corrected"
            f" · {reviews['over_budget']} over budget",
            f"  Ratings   {ratings['confirmed']} confirmed · {ratings['false_positive']} false positives",
            f"  Scans     {scans['complete']} complete · {scans['partial']} partial"
            f" · {scans['stopped']} stopped",
            f"  Changes   {repairs['merged']}/{repairs['total']} repairs merged"
            f" · {fixes['pushed']}/{fixes['total']} review fixes pushed",
        ]
        if reviews["truncated"]:
            lines.append(f"  Review counts cover only the latest {_LIMIT:,} requests in this window.")
    return "\n".join(lines)
