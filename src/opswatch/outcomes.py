"""Read-only, local comparisons of review work. Never query prompts or stored findings."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from math import ceil
from pathlib import Path
from statistics import median

from .review_metrics import STOP_ERRORS, STOP_REASONS, count_coverage, duration_ms, parse_metrics

_FINISHED = {"passed", "partial", "changes_requested"}
_LIMIT = 10000
_CALL_COUNTS = ("nightly_calls", "usage_calls", "input_tokens", "cached_input_tokens", "output_tokens")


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


def _legacy_stop(columns):
    """Map old worker diagnostics inside SQLite. No stored error leaves the query."""
    if "error" not in columns:
        return "NULL", ()
    cases = "WHEN ? THEN ? " * len(STOP_ERRORS)
    inconclusive = ""
    if "started" in columns:
        inconclusive = "WHEN started IS NOT NULL AND error IS NULL THEN 'report_blocked' "
    return (
        f"CASE WHEN status!='blocked' THEN NULL {inconclusive}ELSE CASE error {cases}END END",
        tuple(item for pair in STOP_ERRORS.items() for item in pair),
    )


def _review_rows(db, start, end):
    columns = _columns(db, "pr_reviews")
    if not {"id", "status", "created"} <= columns:
        return []
    metrics = "substr(metrics,1,2049)" if "metrics" in columns else "NULL"
    delivery = "comment_status" if "comment_status" in columns else "NULL"
    # Only the guarded outbox write sets posted and updated together. Observing
    # a later merge changes pr_state and pr_observed_ns, leaving the receipt intact.
    receipt = "NULL,NULL,NULL"
    if {"updated", "started", "comment_attempts"} <= columns:
        receipt = "started,updated,comment_attempts"
    progress = "substr(review_progress,1,2049)" if "review_progress" in columns else "NULL"
    reason, params = _legacy_stop(columns)
    return db.execute(
        f"SELECT status,{metrics},{delivery},{progress},created,{receipt},{reason} FROM pr_reviews "
        "WHERE created>? AND created<=? ORDER BY id DESC LIMIT ?",
        (*params, start, end, _LIMIT + 1),
    )


def _receipt_ms(created, started, updated, attempts, now):
    if type(attempts) is not int or attempts < 1:
        return None
    if duration_ms(created, started) is None or duration_ms(started, updated) is None or updated > now:
        return None
    return duration_ms(created, updated)


def _accumulate_metrics(counts, values):
    counts["measured"] += 1
    if "nightly_calls" in values:
        counts["routed_calls"] += values["calls"]
    for key in ("calls", "batches", "citation_retries", "citation_successes", "over_budget"):
        counts[key] += values[key]
    for key in _CALL_COUNTS:
        counts[key] += values.get(key, 0)
    if "prompt_bytes" in values:
        counts["prompt_bytes"] += values["prompt_bytes"]
        counts["sized"] += 1


def _per_model(models, values, status):
    if not values["calls"]:
        return
    counts = models[values.get("model", "unattributed")]
    counts["jobs"] += 1
    counts["calls_on_stopped_reviews"] += values["calls"] if status in ("blocked", "interrupted") else 0
    if "timed_calls" in values:
        counts["timed_calls"] += values["timed_calls"]
        counts["total_call_ms"] += values["total_call_ms"]
        counts["slowest_call_ms"] = max(counts["slowest_call_ms"], values["slowest_call_ms"])
    for key in ("calls", *_CALL_COUNTS):
        counts[key] += values.get(key, 0)


def _stop_reason(status, values, legacy):
    if status == "interrupted":
        return "interrupted"
    if values.get("over_budget"):
        return "over_budget"
    return values.get("stop_reason") or legacy or "other"


def _sample_metrics(samples, status, values):
    if "queue_wait_ms" in values:
        samples["queue"].append(values["queue_wait_ms"])
    if status in _FINISHED:
        samples["elapsed"].append(values["elapsed_ms"])
        # A partial set of receipts would systematically understate usage per review.
        if values["calls"] and values.get("usage_calls") == values["calls"]:
            samples["tokens"].append(values["input_tokens"] + values["output_tokens"])
    if status == "changes_requested" and "to_findings_ms" in values:
        samples["to_findings"].append(values["to_findings_ms"])


def _sample_delivery(samples, status, delivery, timing, now):
    if status in _FINISHED and delivery == "posted":
        receipt = _receipt_ms(*timing, now)
        if receipt is not None:
            samples["to_receipt"].append(receipt)


def _reviews(db, start, end):
    counts = Counter()
    stopped = Counter()
    coverage = Counter()
    models = defaultdict(Counter)
    samples = defaultdict(list)
    now = time.time()
    truncated = False
    for row in _review_rows(db, start, end):
        if counts["total"] >= _LIMIT:
            truncated = True
            break
        status, raw, delivery, progress, created, started, updated, attempts, legacy = row
        counts["total"] += 1
        counts["finished"] += status in _FINISHED
        counts["with_findings"] += status == "changes_requested"
        if status in _FINISHED:
            limited = count_coverage(coverage, progress)
            counts["limited"] += limited or status == "partial"
        counts["failed_delivery"] += delivery == "failed"
        _sample_delivery(samples, status, delivery, (created, started, updated, attempts), now)
        if status in ("queued", "reviewing"):
            continue
        values = parse_metrics(raw)
        if status in ("blocked", "interrupted"):
            stopped[_stop_reason(status, values or {}, legacy)] += 1
        if not values:
            continue
        _accumulate_metrics(counts, values)
        _per_model(models, values, status)
        _sample_metrics(samples, status, values)
    mid, p95 = _percentiles(samples["elapsed"])
    queue_mid, queue_p95 = _percentiles(samples["queue"])
    findings_mid, findings_p95 = _percentiles(samples["to_findings"])
    receipt_mid, receipt_p95 = _percentiles(samples["to_receipt"])
    tokens_mid, tokens_p95 = _percentiles(samples["tokens"])
    return {
        **{
            k: counts[k]
            for k in (
                "total",
                "finished",
                "with_findings",
                "limited",
                "failed_delivery",
                "measured",
                "calls",
                "nightly_calls",
                "routed_calls",
                "usage_calls",
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "batches",
                "citation_retries",
                "citation_successes",
                "over_budget",
                "prompt_bytes",
                "sized",
            )
        },
        "stopped": stopped.total(),
        "stopped_by_reason": dict(stopped),
        "by_model": {key: dict(models[key]) for key in sorted(models)},
        "file_coverage": dict(coverage) or None,
        "timed": len(samples["elapsed"]),
        "timed_queue": len(samples["queue"]),
        "median_queue_wait_ms": queue_mid,
        "p95_queue_wait_ms": queue_p95,
        "median_ms": mid,
        "p95_ms": p95,
        "timed_findings": len(samples["to_findings"]),
        "median_to_findings_ms": findings_mid,
        "p95_to_findings_ms": findings_p95,
        "timed_receipts": len(samples["to_receipt"]),
        "median_to_receipt_ms": receipt_mid,
        "p95_to_receipt_ms": receipt_p95,
        "reviews_with_full_usage": len(samples["tokens"]),
        "median_review_tokens": tokens_mid,
        "p95_review_tokens": tokens_p95,
        "truncated": truncated,
    }


def _ratings(db, start, end):
    counts = Counter()
    # Attribute a decision to its original review, even after a later correction.
    if {"review_id", "decision"} <= _columns(db, "finding_feedback") and {
        "id",
        "created",
        "status",
    } <= _columns(db, "pr_reviews"):
        counts.update(
            dict(
                db.execute(
                    "SELECT decision,count(*) FROM finding_feedback WHERE review_id IN ("
                    "SELECT id FROM pr_reviews WHERE created>? AND created<=? ORDER BY id DESC LIMIT ?"
                    ") GROUP BY decision",
                    (start, end, _LIMIT),
                )
            )
        )
    rated = counts["confirmed"] + counts["false_positive"]
    return {
        "confirmed": counts["confirmed"],
        "false_positive": counts["false_positive"],
        "rated": rated,
        "precision": counts["confirmed"] / rated if rated else None,
    }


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


def _usage_text(reviews):
    if not reviews["usage_calls"]:
        return "unmeasured"
    return (
        f"{reviews['input_tokens']:,} input ({reviews['cached_input_tokens']:,} cached)"
        f" · {reviews['output_tokens']:,} output"
    )


def _file_text(coverage):
    count = coverage["reviews"]
    labels = {
        "generated_files": "generated",
        "lock_files": "lockfile" if coverage["lock_files"] == 1 else "lockfiles",
        "binary_files": "binary",
        "filtered_files": "filtered",
        "unclassified_files": "unclassified",
    }
    detail = "".join(f" · {coverage[k]} {label}" for k, label in labels.items() if coverage[k])
    return (
        f"  Files     {coverage['omitted_files']} of {coverage['files']} omitted"
        f" across {count} measured {'review' if count == 1 else 'reviews'}{detail}"
    )


def _breakdown_text(reviews):
    if coverage := reviews["file_coverage"]:
        yield _file_text(coverage)
    reasons = reviews["stopped_by_reason"]
    if reasons:
        detail = " · ".join(f"{STOP_REASONS[key]} {count}" for key, count in reasons.items())
        yield f"  Stops     {detail}"
    for model, values in reviews["by_model"].items():
        name = "Unattributed" if model == "unattributed" else model
        yield (
            f"  {name}   {values['calls']} calls across {values['jobs']} jobs"
            f" · {values['usage_calls']} reporting · {_usage_text(values)}"
        )
        if stopped := values.get("calls_on_stopped_reviews"):
            yield f"    {stopped} {'call' if stopped == 1 else 'calls'} on stopped reviews"
        if timed := values.get("timed_calls"):
            yield (
                f"    {timed} timed {'call' if timed == 1 else 'calls'}"
                f" · mean {values['total_call_ms'] / timed / 1000:.2f}s"
                f" · slowest {values['slowest_call_ms'] / 1000:.2f}s"
            )


def outcomes_text(report):
    def duration(value):
        return "unmeasured" if value is None else f"{value / 1000:.2f}s"

    def count(value):
        return "unmeasured" if value is None else f"{value:,}"

    lines = ["Local outcomes · retained history"]
    for key, label in (("current", "Last"), ("previous", "Previous")):
        period = report[key]
        reviews, ratings = period["reviews"], period["ratings"]
        scans, fixes, repairs = period["scans"], period["fixes"], period["repairs"]
        verification = period["verification"]
        precision = f"{ratings['precision']:.1%}" if ratings["rated"] else "unmeasured"
        lines += [
            f"{label} {report['days']} days",
            f"  Reviews   {reviews['finished']} of {reviews['total']} finished · {reviews['limited']} limited"
            f" · {reviews['stopped']} stopped · {reviews['failed_delivery']} delivery failures",
            *_breakdown_text(reviews),
            f"  Queue     median {duration(reviews['median_queue_wait_ms'])}"
            f" · p95 {duration(reviews['p95_queue_wait_ms'])} · {reviews['timed_queue']} timed jobs",
            f"  Runtime   median {duration(reviews['median_ms'])} · p95 {duration(reviews['p95_ms'])}"
            f" · {reviews['timed']} timed completions",
            f"  Request to findings   median {duration(reviews['median_to_findings_ms'])}"
            f" · p95 {duration(reviews['p95_to_findings_ms'])} · {reviews['timed_findings']} timed reviews",
            f"  Request to GitHub receipt   median {duration(reviews['median_to_receipt_ms'])}"
            f" · p95 {duration(reviews['p95_to_receipt_ms'])} · {reviews['timed_receipts']} timed posts",
            f"  Prompt input   {reviews['prompt_bytes']:,} bytes across {reviews['sized']} measured jobs",
            f"  Tokens    {_usage_text(reviews)}"
            f" · usage reported for {reviews['usage_calls']}/{reviews['calls']} calls",
            f"  Tokens per review   median {count(reviews['median_review_tokens'])}"
            f" · p95 {count(reviews['p95_review_tokens'])}"
            f" · {reviews['reviews_with_full_usage']} fully measured",
            f"  Calls     {reviews['calls']} across {reviews['measured']} measured jobs"
            f" · {reviews['citation_successes']}/{reviews['citation_retries']} citations corrected"
            f" · {reviews['over_budget']} over budget",
            f"  Ratings   {ratings['confirmed']} confirmed · {ratings['false_positive']} false positives",
            f"  Precision on rated findings   {precision} · {ratings['rated']} rated",
            f"  Scans     {scans['complete']} complete · {scans['partial']} partial"
            f" · {scans['stopped']} stopped",
            f"  Changes   {repairs['merged']}/{repairs['total']} repairs merged"
            f" · {fixes['pushed']}/{fixes['total']} review fixes pushed",
        ]
        if reviews["nightly_calls"]:
            lines.append(f"  Nightly   {reviews['nightly_calls']} calls without per-call token receipts")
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
