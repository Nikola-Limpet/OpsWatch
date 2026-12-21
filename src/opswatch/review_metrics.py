"""Local PR review measurements. Never include prompts, responses or identifiers."""

import json
import time
from dataclasses import asdict, dataclass

_FIELDS = ("elapsed_ms", "batches", "calls", "citation_retries", "citation_successes", "over_budget")
_USAGE = ("input_tokens", "cached_input_tokens", "output_tokens")
_MAX_MS = 365 * 86400000
_MAX_COUNT = 2**31 - 1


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
    usage_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def count_call(self, prompt, *, nightly=False):
        self.calls += 1
        self.nightly_calls += int(nightly)
        self.prompt_bytes += len(prompt.encode())

    def count_usage(self, events):
        if receipt := _codex_usage(events):
            self.usage_calls += 1
            for field, value in receipt.items():
                setattr(self, field, getattr(self, field) + value)

    def record(self, status, created, began, claimed):
        if status == "queued":
            return None
        self.elapsed_ms = round((time.monotonic() - began) * 1000)
        values = asdict(self)
        if not self.usage_calls:
            for k in ("usage_calls", *_USAGE):
                del values[k]
        # The final claim includes time spent waiting for quota and earlier read retries.
        if (wait := duration_ms(created, claimed)) is not None:
            values["queue_wait_ms"] = wait
        # Only a revision-checked verdict makes a finding actionable. Delivery may occur hours later.
        if status == "changes_requested" and (lead := duration_ms(created, time.time())) is not None:
            values["to_findings_ms"] = lead
        return json.dumps(values)


def parse_metrics(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        return None
    try:
        values = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None
    if not _counts(values, _FIELDS):
        return None
    if not values["citation_successes"] <= values["citation_retries"] <= 1 or values["over_budget"] > 1:
        return None
    numbers = {key: values[key] for key in _FIELDS}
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


def attach_metrics(db, jobs):
    """Attach validated numbers only on the private dashboard."""
    if not jobs or "metrics" not in {row[1] for row in db.execute("PRAGMA table_info(pr_reviews)")}:
        return
    by_id = {int(job["id"][3:]): job for job in jobs}
    for identity, raw in db.execute(
        "SELECT id,substr(metrics,1,2049) FROM pr_reviews WHERE id IN (SELECT value FROM json_each(?)) "
        "AND status NOT IN ('queued','reviewing')",
        (json.dumps(list(by_id)),),
    ):
        if numbers := parse_metrics(raw):
            by_id[identity]["local_metrics"] = numbers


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
