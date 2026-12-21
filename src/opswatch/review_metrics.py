"""Local PR review measurements. Never include prompts, responses or identifiers."""

import json
import time
from dataclasses import asdict, dataclass


@dataclass
class ReviewMetrics:
    elapsed_ms: int = 0
    batches: int = 0
    calls: int = 0
    citation_retries: int = 0
    citation_successes: int = 0
    over_budget: int = 0
    prompt_bytes: int = 0

    def count_call(self, prompt):
        self.calls += 1
        self.prompt_bytes += len(prompt.encode())

    def record(self, status, created, began):
        if status == "queued":
            return None
        self.elapsed_ms = round((time.monotonic() - began) * 1000)
        values = asdict(self)
        # Only a revision-checked verdict makes a finding actionable. Delivery may occur hours later.
        if status == "changes_requested":
            lead = time.time() - created
            if 0 <= lead <= 365 * 86400:
                values["to_findings_ms"] = round(lead * 1000)
        return json.dumps(values)


_FIELDS = asdict(ReviewMetrics()).keys() - {"prompt_bytes"}


def parse_metrics(raw):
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
    numbers = {key: values[key] for key in _FIELDS}
    for key, limit in (("prompt_bytes", 2**31 - 1), ("to_findings_ms", 365 * 86400000)):
        if type(values.get(key)) is int and 0 <= values[key] <= limit:
            numbers[key] = values[key]
    return numbers


def recent_totals(db):
    totals = dict.fromkeys(sorted(_FIELDS), 0)
    count = 0
    for (raw,) in db.execute(
        "SELECT substr(metrics,1,2049) FROM pr_reviews WHERE metrics IS NOT NULL "
        "AND status NOT IN ('queued','reviewing') ORDER BY id DESC LIMIT 1000"
    ):
        if not (values := parse_metrics(raw)):
            continue
        count += 1
        for key in totals:
            totals[key] += values[key]
    return {"reviews": count, **totals} if count else None
