"""Local PR review measurements. Never include prompts, responses or private identifiers."""

import json
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from .codex_models import PUBLIC_CODEX_MODELS

_FIELDS = ("elapsed_ms", "batches", "calls", "citation_retries", "citation_successes", "over_budget")
_USAGE = ("input_tokens", "cached_input_tokens", "output_tokens")
_CALL_TIMING = ("timed_calls", "total_call_ms", "slowest_call_ms")
_MAX_MS = 365 * 86400000
_MAX_COUNT = 2**31 - 1

STOP_REASONS = {
    "superseded": "Revision changed",
    "interrupted": "Interrupted",
    "auth": "Sign-in required",
    "policy": "Policy restriction",
    "ineligible": "PR ineligible",
    "incomplete_diff": "Incomplete diff",
    "over_budget": "Batch limit",
    "filtered": "No reviewable changes",
    "timeout": "Timed out",
    "rejected": "Provider rejected input",
    "invalid_response": "Invalid reviewer report",
    "report_blocked": "Review inconclusive",
    "other": "Other or unknown",
}
# Exact worker diagnostics only. Older rows may have no metrics. Never
# search a model response, a diff or a provider message for a reason.
STOP_ERRORS = {
    "A new push superseded this revision.": "superseded",
    "PR changed while fetching the diff. Request a new review.": "superseded",
    "PR changed between review batches. Request a new review.": "superseded",
    "PR changed during review. Request a new review.": "superseded",
    "The PR revision moved during fetch. Request a new review.": "superseded",
    "Review base changed.": "superseded",
    "Expected an open PR targeting the configured base branch": "ineligible",
    "The diff does not cover all reported files and changes. Review manually.": "incomplete_diff",
    "Could not verify the PR merge base. Review manually.": "incomplete_diff",
    "Could not verify the signed-in GitHub account for Nightly.": "auth",
    "No usable Codex login. Run codex login as the worker user or set CODEX_API_KEY.": "auth",
    "Check CODEX_API_KEY. It must contain no whitespace.": "auth",
    "Codex access check timed out. Check the worker's CLI and login.": "timeout",
    "Every PR commit must have a verified personal signature from the signed-in GitHub account.": "policy",
    "Signature policy changed. Request a new review.": "policy",
    "Nightly reviews require a verified same-repository PR. Forks are unsupported.": "policy",
    "Nightly requires the signed-in account to author the PR and every commit. "
    "Use the read-only Codex reviewer for other contributors.": "policy",
}


def _allowed(value, choices):
    return isinstance(value, str) and value in choices


def _labels(values):
    labels = {}
    if values["calls"] and _allowed(values.get("model"), PUBLIC_CODEX_MODELS):
        labels["model"] = values["model"]
    if _allowed(values.get("stop_reason"), STOP_REASONS):
        labels["stop_reason"] = values["stop_reason"]
    return labels


def _counts(values, fields):
    return isinstance(values, dict) and all(
        type(values.get(k)) is int and 0 <= values[k] <= _MAX_COUNT for k in fields
    )


def _valid_usage(data):
    return _counts(data, _USAGE) and data["cached_input_tokens"] <= data["input_tokens"]


def duration_ms(start, end):
    if type(start) in (int, float) and type(end) in (int, float) and 0 <= start <= end <= 2**53:
        if end - start <= 365 * 86400:
            return round((end - start) * 1000)
    return None


def _unique_fields(pairs):
    values = dict(pairs)
    if len(pairs) != len(values):
        raise ValueError("Ambiguous review metrics")
    return values


def _codex_usage(events):
    """Take only a single CLI completion receipt. Model text is never an event."""
    if not isinstance(events, str) or len(events) > 1024 * 1024:
        return None
    receipt = None
    # Only LF is a record delimiter. Other Unicode line separators can occur
    # unescaped inside JSON strings, including in untrusted source text.
    for line in events.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict):
            return None
        if event.get("type") == "turn.completed":
            if receipt is not None or not _valid_usage(event.get("usage")):
                return None
            receipt = {k: event["usage"][k] for k in _USAGE}
    return receipt


@dataclass
class ReviewMetrics:
    elapsed_ms: int = 0
    batches: int = 0
    calls: int = 0
    nightly_calls: int = 0
    citation_retries: int = 0
    citation_successes: int = 0
    over_budget: int = 0
    prompt_bytes: int = 0
    timed_calls: int = 0
    total_call_ms: int = 0
    slowest_call_ms: int = 0
    usage_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    model: str | None = None
    stop_reason: str | None = None

    def note_stop(self, reason):
        # Two reviewers can fail in either order. Prefer the same specific
        # reason in both cases and attribute each stopped request only once.
        for key in STOP_REASONS:
            if key in (reason, self.stop_reason):
                self.stop_reason = key
                return

    @contextmanager
    def measure_call(self, prompt, *, nightly=False):
        """Track time spent waiting for each reviewer, including cancellation and failed attempts."""
        self.calls += 1
        self.nightly_calls += int(nightly)
        self.prompt_bytes += len(prompt.encode())
        started = time.monotonic()
        try:
            yield
        finally:
            # Roles overlap. Their combined wait is never the runtime of the job.
            duration = round((time.monotonic() - started) * 1000)
            self.timed_calls += 1
            self.total_call_ms += duration
            self.slowest_call_ms = max(self.slowest_call_ms, duration)

    def count_usage(self, events):
        if receipt := _codex_usage(events):
            self.usage_calls += 1
            for field, value in receipt.items():
                setattr(self, field, getattr(self, field) + value)

    def record(self, status, created, began, claimed, *, error=None):
        if status == "queued":
            return None
        self.elapsed_ms = round((time.monotonic() - began) * 1000)
        values = asdict(self)
        values.pop("model")
        values.pop("stop_reason")
        values.update(_labels(vars(self)))
        if status == "interrupted":
            values["stop_reason"] = "interrupted"
        elif status == "blocked":
            fallback = "over_budget" if self.over_budget else values.get("stop_reason", "other")
            values["stop_reason"] = STOP_ERRORS.get(error, fallback)
        else:
            values.pop("stop_reason", None)
        if not self.usage_calls:
            for k in ("usage_calls", *_USAGE):
                del values[k]
        if not self.timed_calls:
            for k in _CALL_TIMING:
                del values[k]
        # The final claim includes time spent waiting for quota and earlier read retries.
        if (wait := duration_ms(created, claimed)) is not None:
            values["queue_wait_ms"] = wait
        # Only a revision-checked verdict makes a finding actionable. Delivery may occur hours later.
        if status == "changes_requested" and (lead := duration_ms(created, time.time())) is not None:
            values["to_findings_ms"] = lead
        return json.dumps(values)


def _valid_call_timing(values):
    if not _counts(values, _CALL_TIMING):
        return False
    timed, total, slowest = (values[k] for k in _CALL_TIMING)
    return (
        0 < timed <= values["calls"]
        and slowest <= values["elapsed_ms"]
        and slowest <= total <= slowest * timed
    )


def _optional_numbers(values):
    numbers = {}
    if _valid_call_timing(values):
        numbers.update({k: values[k] for k in _CALL_TIMING})
    if type(values.get("nightly_calls")) is int and 0 <= values["nightly_calls"] <= values["calls"]:
        numbers["nightly_calls"] = values["nightly_calls"]
    if (
        _valid_usage(values)
        and type(values.get("usage_calls")) is int
        and 0 < values["usage_calls"] <= values["calls"] - numbers.get("nightly_calls", 0)
    ):
        numbers.update({k: values[k] for k in ("usage_calls", *_USAGE)})
    for key, limit in (("prompt_bytes", _MAX_COUNT), ("to_findings_ms", _MAX_MS), ("queue_wait_ms", _MAX_MS)):
        if type(values.get(key)) is int and 0 <= values[key] <= limit:
            numbers[key] = values[key]
    return numbers


def _local_record(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        return None
    try:
        values = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None
    return values if isinstance(values, dict) else None


def parse_metrics(raw):
    values = _local_record(raw)
    if not _counts(values, _FIELDS):
        return None
    if not values["citation_successes"] <= values["citation_retries"] <= 1 or values["over_budget"] > 1:
        return None
    numbers = {key: values[key] for key in _FIELDS}
    return numbers | _optional_numbers(values) | _labels(values)


def count_coverage(totals, raw):
    """Count files once per finished review. Legacy reports may only indicate a limitation."""
    progress = _local_record(raw)
    if not progress or not _counts(progress, progress.keys()):
        return False
    limited = bool(progress.get("masked_lines") or progress.get("omitted_files"))
    files = progress.get("files", 0)
    omitted = progress.get("omitted_files")
    if not files or omitted is None or omitted > files:
        return limited
    totals["reviews"] += 1
    totals["files"] += files
    totals["omitted_files"] += omitted
    kinds = ("generated_files", "binary_files", "lock_files", "filtered_files")
    breakdown = {kind: progress.get(kind, 0) for kind in kinds}
    if sum(breakdown.values()) > omitted:
        # Inconsistent subtotals cannot explain any exclusions reliably.
        breakdown = dict.fromkeys(kinds, 0)
    totals.update(breakdown)
    totals["unclassified_files"] += omitted - sum(breakdown.values())
    return limited


def attach_metrics(db, jobs):
    """Attach validated numbers and fixed labels only on the private dashboard."""
    if not jobs or "metrics" not in {row[1] for row in db.execute("PRAGMA table_info(pr_reviews)")}:
        return
    by_id = {int(job["id"][3:]): job for job in jobs}
    for identity, raw, status in db.execute(
        "SELECT id,substr(metrics,1,2049),status FROM pr_reviews "
        "WHERE id IN (SELECT value FROM json_each(?)) "
        "AND status NOT IN ('queued','reviewing')",
        (json.dumps(list(by_id)),),
    ):
        if values := parse_metrics(raw):
            if status not in ("blocked", "interrupted"):
                values.pop("stop_reason", None)
            by_id[identity]["local_metrics"] = values


def recent_totals(db):
    totals = dict.fromkeys(
        (*_FIELDS, "nightly_calls", "usage_calls", *_USAGE, "queue_wait_ms", "timed_queue"), 0
    )
    count = 0
    for (raw,) in db.execute(
        "SELECT substr(metrics,1,2049) FROM pr_reviews WHERE metrics IS NOT NULL "
        "AND status NOT IN ('queued','reviewing') ORDER BY id DESC LIMIT 1000"
    ):
        if not (values := parse_metrics(raw)):
            continue
        count += 1
        totals["timed_queue"] += "queue_wait_ms" in values
        for key in values.keys() & totals.keys():
            totals[key] += values[key]
    return {"reviews": count, **totals} if count else None
