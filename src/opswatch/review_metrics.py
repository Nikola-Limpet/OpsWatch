"""Local PR review measurements. Never include prompts, responses or identifiers."""

import json
from dataclasses import asdict, dataclass


@dataclass
class ReviewMetrics:
    elapsed_ms: int = 0
    batches: int = 0
    calls: int = 0
    citation_retries: int = 0
    citation_successes: int = 0
    over_budget: int = 0


def recent_totals(db):
    totals = asdict(ReviewMetrics())
    count = 0
    for (raw,) in db.execute(
        "SELECT metrics FROM pr_reviews WHERE metrics IS NOT NULL ORDER BY id DESC LIMIT 1000"
    ):
        try:
            values = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(values, dict) or not all(
            type(values.get(k)) is int and values[k] >= 0 for k in totals
        ):
            continue
        count += 1
        for key in totals:
            totals[key] += values[key]
    return {"reviews": count, **totals} if count else None
