"""Notification relevance without discarding incident evidence."""

from __future__ import annotations

import time


def quiet_resolution(item: dict) -> bool:
    """A quiet window is different from a confirmed healthy measurement."""
    if item.get("kind") in {"application error", "security"}:
        return True
    recovery = item.get("evidence", {}).get("recovery")
    return (
        item.get("kind") == "query performance"
        and isinstance(recovery, dict)
        and recovery.get("sample_status") == "no_recent_sample"
    )


def coverage_limit(item: dict) -> bool:
    evidence = item.get("evidence", {})
    count, limit = evidence.get("records"), evidence.get("limit")
    return (
        item.get("kind") == "monitoring"
        and isinstance(count, (int, float))
        and isinstance(limit, (int, float))
        and limit > 0
        and count >= limit
    )


class Notifications:
    def __init__(self, config, store):
        self.settings, self.store = config.telegram, store

    def _repeated_error(self, item: dict) -> bool:
        threshold = self.settings.important_error_threshold
        if not threshold or item.get("kind") != "application error":
            return False
        # Count distinct observed events in this incident, not Sentry's lifetime total.
        key = item.get("key", "")
        status = item.get("evidence", {}).get("status")
        server_error = key.startswith("log:") and type(status) is int and 500 <= status < 600
        return (server_error or key.startswith("sentry:")) and item["occurrences"] >= threshold

    def eligible(self, item: dict, now: float | None = None, check_pending: bool = False) -> bool:
        if self.settings.notifications == "all":
            return True
        now = time.time() if now is None else now
        if coverage_limit(item):
            return False
        if item.get("event") == "recurred":
            return not (
                check_pending
                and self.store.db.execute(
                    "SELECT 1 FROM outbox WHERE json_extract(payload,'$.id')=? LIMIT 1", (item["id"],)
                ).fetchone()
            )
        previous = self.store.get("notification:" + item["ref"], {})
        recovered = item.get("event") == "resolved" or item.get("status") == "resolved"
        if recovered:
            return bool(
                previous
                and not previous.get("recovered")
                and not quiet_resolution(item)
                and item["updated"] - item["opened"] >= self.settings.recovery_after_seconds
            )
        if (
            item["severity"] != "critical"
            and now - item["opened"] < self.settings.warning_after_seconds
            and not self._repeated_error(item)
        ):
            return False
        if (
            previous
            and not (item["severity"] == "critical" and previous.get("severity") != "critical")
            and now - previous["sent_at"] < self.settings.repeat_after_seconds
        ):
            return False
        if (
            check_pending
            and self.store.db.execute(
                "SELECT 1 FROM outbox WHERE json_extract(payload,'$.id')=? LIMIT 1", (item["id"],)
            ).fetchone()
        ):
            return False
        return True

    def diagnoses(self, item: dict) -> bool:
        if self.settings.notifications == "all":
            return True
        return item.get("kind") != "monitoring" and item.get("severity") == "critical"
