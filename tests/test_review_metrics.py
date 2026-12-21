import json
from types import SimpleNamespace

import pytest

from opswatch import review_metrics
from opswatch.codex_models import PUBLIC_CODEX_MODELS
from opswatch.codex_runtime import codex_model
from opswatch.config import Config
from opswatch.review_metrics import ReviewMetrics, parse_metrics

USAGE = {"input_tokens": 15, "cached_input_tokens": 5, "output_tokens": 7}
RECEIPT = json.dumps({"type": "turn.completed", "usage": USAGE})


def test_default_review_model_is_public_and_round_trips_through_local_metrics():
    model = codex_model(Config())
    assert model in PUBLIC_CODEX_MODELS
    data = ReviewMetrics(calls=1, model=model)
    saved = data.record("passed", 0, review_metrics.time.monotonic(), 1)
    assert parse_metrics(saved)["model"] == model


@pytest.mark.parametrize(
    "invalid", ["private-account", "gpt-6.1-sol-private", "gpt-6.1-sol\n", 42, [], {"id": "sensitive"}]
)
def test_model_and_stop_reason_allowlists_apply_on_write_and_read(invalid):
    data = ReviewMetrics(calls=1, model=invalid, stop_reason=invalid)
    saved = data.record("blocked", 0, review_metrics.time.monotonic(), 1)
    parsed = json.loads(saved)
    assert "model" not in parsed
    assert parsed["stop_reason"] == "other"
    assert "private" not in saved
    untrusted = parse_metrics(json.dumps({**parsed, "stop_reason": invalid, "model": invalid}))
    assert "stop_reason" not in untrusted
    assert "model" not in untrusted
    assert untrusted["calls"] == 1


@pytest.mark.parametrize("ordered", [("rejected", "timeout"), ("timeout", "rejected")])
def test_one_stop_per_review_is_independent_of_reviewer_completion_order(ordered):
    data = ReviewMetrics(calls=2, model="gpt-6.3-astra")
    start = review_metrics.time.monotonic()
    for reason in ordered:
        data.note_stop(reason)
    result = parse_metrics(data.record("blocked", 0, start, 1))
    assert result["stop_reason"] == "timeout"
    assert result["model"] == "gpt-6.3-astra"
    assert parse_metrics(data.record("interrupted", 0, start, 1))["stop_reason"] == "interrupted"
    assert "stop_reason" not in parse_metrics(data.record("passed", 0, start, 1))
    data.calls = 0
    assert "model" not in parse_metrics(data.record("blocked", 0, start, 1))


@pytest.mark.parametrize(
    "events",
    [
        None,
        b"not text",
        "",
        "{}",
        "[]",
        "null",
        "{" + "z" * 1024**2,
        "{" + "\n" + RECEIPT,
        RECEIPT + "\n" + RECEIPT,
        RECEIPT.replace('"type":', '"type":"item.completed","type":'),
        RECEIPT.replace('"input_tokens":', '"input_tokens":0,"input_tokens":'),
        '{"type":"turn.completed","usage":{}}',
        json.dumps({"type": "item.completed", "text": f"\u2028{RECEIPT}\u2028"}, ensure_ascii=False),
        *[
            json.dumps({"type": "turn.completed", "usage": {**USAGE, **bad}})
            for bad in (
                {"input_tokens": 3},
                {"output_tokens": 1.1},
                {"output_tokens": -2},
                {"cached_input_tokens": True},
                {"cached_input_tokens": "5"},
                {"input_tokens": 2**31},
                {"input_tokens": None},
            )
        ],
    ],
)
def test_unsupported_or_ambiguous_receipts_are_unmeasured(events):
    metrics = ReviewMetrics(calls=1)
    metrics.count_usage(events)
    data = parse_metrics(metrics.record("passed", 5, review_metrics.time.monotonic(), 4))
    assert data["calls"] == 1
    assert "usage_calls" not in data
    assert "input_tokens" not in data
    assert "queue_wait_ms" not in data


def test_timing_boundaries_and_combined_receipts(monkeypatch):
    monkeypatch.setattr(review_metrics, "time", SimpleNamespace(time=lambda: 116.25, monotonic=lambda: 51.25))
    metrics = ReviewMetrics(calls=3)
    for events in (RECEIPT, "not JSON", RECEIPT):
        metrics.count_usage(events)
    assert metrics.record("queued", 100, 50, 115) is None
    for start in (False, None, "x", float("nan"), 2**1024):
        damaged_clock = parse_metrics(metrics.record("changes_requested", start, 50, 115))
        assert "queue_wait_ms" not in damaged_clock
        assert "to_findings_ms" not in damaged_clock
    data = parse_metrics(metrics.record("changes_requested", 100, 50, 115))
    assert (data["queue_wait_ms"], data["elapsed_ms"], data["to_findings_ms"]) == (15000, 1250, 16250)
    assert data["usage_calls"] == 2
    assert data["output_tokens"] == 14
    assert data["input_tokens"] == 30
    assert data["cached_input_tokens"] == 10
    for damaged in ({"usage_calls": 4}, {"cached_input_tokens": 31}, {"input_tokens": "private"}):
        parsed = parse_metrics(json.dumps({**data, **damaged, "queue_wait_ms": False, "body": "private"}))
        assert "usage_calls" not in parsed
        assert "output_tokens" not in parsed
        assert "queue_wait_ms" not in parsed
        assert parsed["elapsed_ms"] == 1250
        assert "private" not in str(parsed)


def test_nightly_calls_are_counted_without_borrowing_another_calls_tokens():
    metrics = ReviewMetrics()
    started = review_metrics.time.monotonic()
    with metrics.measure_call("redacted", nightly=True), metrics.measure_call("ok"):
        metrics.count_usage(RECEIPT)
    raw = metrics.record("passed", 1, started, 1)
    result = parse_metrics(raw)
    assert result["calls"] == 2
    assert result["nightly_calls"] == 1
    assert result["usage_calls"] == 1
    assert "usage_calls" not in parse_metrics(json.dumps({**result, "usage_calls": 2}))
    assert parse_metrics(raw.replace('"calls":', '"calls":1,"calls":')) is None


def test_overlapping_calls_and_timeouts_have_independent_waits_without_prompt_data(monkeypatch):
    ticks = iter([1, 1.5, 3, 3.25, 4])
    monkeypatch.setattr(review_metrics, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    metrics = ReviewMetrics()
    with metrics.measure_call("private-one", nightly=True):
        with pytest.raises(TimeoutError), metrics.measure_call("private-two", nightly=True):
            raise TimeoutError("private-error")
    raw = metrics.record("blocked", 0, 1, 0)
    assert "private" not in raw
    record = parse_metrics(raw)
    assert record["elapsed_ms"] == 3000
    assert record["timed_calls"] == record["nightly_calls"] == 2
    assert record["slowest_call_ms"] == 2250
    assert record["total_call_ms"] == 3750
    assert "usage_calls" not in record
    for bad in (
        {"timed_calls": True},
        {"timed_calls": 3},
        {"timed_calls": 0},
        {"total_call_ms": -1},
        {"total_call_ms": 4501},
        {"slowest_call_ms": 3001},
        {"slowest_call_ms": "private"},
        {"total_call_ms": 100},
    ):
        parsed = parse_metrics(json.dumps({**record, **bad}))
        assert parsed["calls"] == 2
        assert not {"timed_calls", "total_call_ms", "slowest_call_ms"} & parsed.keys()
