"""Read-only checks for the monitor itself, independent of application incidents."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .config import Config, Target
from .review_metrics import recent_totals
from .verification_delay import verification_problem

# The monitor runs its loop even between infrequent target checks.
MONITOR_TIMEOUT = 180
REPAIR_TIMEOUT = 60
STUDIO_TIMEOUT = 30
BRIDGE_TIMEOUT = 90


def recent(timestamp: float | None, now: float, limit: int) -> bool:
    return type(timestamp) in (int, float) and 0 < timestamp <= now and now - timestamp <= limit


def recent_sample(checked: float | None, now: float, interval: int) -> bool:
    return recent(checked, now, interval * 3 + 30)


def worker_advisories(state, now):
    """Never carry forward a positive result from an offline worker or raw state into a relay."""
    from .security_scan import advisory_age

    data = state.get("scan_advisories")
    if not recent(state.get("review_heartbeat"), now, REPAIR_TIMEOUT) or not isinstance(data, dict):
        return None
    updated = data.get("updated_at")
    if data.get("status") == "missing" and updated is None:
        return advisory_age(None, now)
    if (
        data.get("status") in ("current", "stale")
        and type(updated) in (float, int)
        and 0 < updated < 253402300800
    ):
        return advisory_age(updated, now)
    return {"status": "unavailable", "updated_at": None}


def periodic(check: dict) -> bool:
    # Earlier monitors only advanced the file cursor on complete lines.
    # An idle, successful cursor can be old. Incomplete reads still matter.
    return check["kind"] not in {"application error", "security", "query performance"} and not (
        check["key"] == "file-cursor" and check["healthy"] == 1
    )


def applicable(target: Target, key: str) -> bool:
    """Exclude checks retired by a configuration change, retaining incident history."""
    if key.startswith("unit:"):
        return target.kind == "server" and key[5:] in target.units
    if key.startswith("docker:"):
        return target.kind == "server" and key[7:] in target.containers
    if key in {"http", "http-probe", "http-latency"}:
        return target.kind in {"http", "railway", "vercel"} and bool(target.url)
    return {
        "runtime-logs": target.kind in {"railway", "vercel"} and target.logs,
        "http-logs": target.kind == "railway" and target.logs,
        "log-coverage": target.kind == "server" and target.logs and bool(target.units),
        "file-cursor": target.kind == "logfile",
        "health-url": target.kind == "vercel",
        "query-statistics": target.kind == "postgres",
        "database": target.kind == "postgres",
        "issue-coverage": target.kind == "sentry",
        "deployment": target.kind in {"railway", "vercel"},
    }.get(key, True)


def monitor_status(heartbeat: float | None, now: float) -> str:
    if not heartbeat:
        return "not_started"
    return "running" if recent(heartbeat, now, MONITOR_TIMEOUT) else "stale"


def _coverage_keys(target: Target, checks: dict):
    yield "collector"
    yield "processing"
    for key in ("issue-coverage", "runtime-logs", "http-logs"):
        if applicable(target, key):
            yield key
    # These are conditional on the collector version, connection or endpoint.
    # A failed connection is an application outage. A challenge hides the result.
    for key in ("http-probe", "health-url", "query-statistics", "log-coverage", "file-cursor"):
        if not applicable(target, key) or (target.id, key) not in checks:
            continue
        healthy, _ = checks[target.id, key]
        if (key == "http-probe" and healthy is None) or (key == "file-cursor" and healthy == 1):
            continue
        yield key


def _read_health_data(config: Config) -> tuple[dict, dict, int, int]:
    """Read only heartbeat timestamps, monitoring results and delivery counts."""
    database = Path(config.data_dir).resolve() / "opswatch.sqlite3"
    state, checks = {}, {}
    delivery_problems = studio_work = 0
    if database.exists():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.execute("BEGIN")
            state = {
                name: json.loads(value)
                for name, value in db.execute(
                    "SELECT name, value FROM state WHERE name IN "
                    "('heartbeat', 'repair_heartbeat', 'review_heartbeat', 'auto_review_since', "
                    "'studio_heartbeat', 'last_external_heartbeat', 'auto_review_scan', 'scan_advisories', "
                    "'cloud_bridge_heartbeat', 'cloud_bridge_last_error', "
                    "'telegram_unavailable', 'monitor_restart_required')"
                )
            }
            checks = {
                (target, key): (healthy, checked)
                for target, key, healthy, checked in db.execute(
                    "SELECT target, key, healthy, checked FROM checks WHERE kind='monitoring'"
                )
            }
            # Studio is optional and its tables are created on the first use.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_jobs'").fetchone():
                studio_work = db.execute(
                    "SELECT count(*) FROM studio_jobs WHERE status IN ('queued','running')"
                ).fetchone()[0]
            # Manual work can be queued with automatic PR discovery disabled.
            for table, statuses in (
                ("pr_reviews", "('queued','reviewing')"),
                ("repository_scans", "('queued','preparing','scanning')"),
            ):
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if not columns:
                    continue
                if table == "pr_reviews" and "metrics" in columns:
                    state["review_metrics"] = recent_totals(db)
                if table == "pr_reviews" and "comment_status" in columns:
                    state["failed_comments"] = db.execute(
                        "SELECT count(*) FROM pr_reviews WHERE comment_status='failed'"
                    ).fetchone()[0]
                extra = " OR comment_status='pending'" if "comment_status" in columns else ""
                if db.execute(f"SELECT 1 FROM {table} WHERE status IN {statuses}{extra} LIMIT 1").fetchone():
                    state["review_work"] = True
                if (
                    table == "repository_scans"
                    and db.execute("SELECT 1 FROM repository_scans LIMIT 1").fetchone()
                ):
                    state["scans_used"] = True
            if config.telegram.enabled:
                delivery_problems = db.execute(
                    "SELECT count(*) FROM outbox WHERE attempts > 0 OR created < ?",
                    (time.time() - MONITOR_TIMEOUT,),
                ).fetchone()[0]
                if db.execute("PRAGMA table_info(repair_notification_retries)").fetchone():
                    delivery_problems += db.execute(
                        """SELECT count(*) FROM repair_notification_retries r
                        JOIN repair_jobs j ON r.job_id=j.id AND r.updated=j.updated
                        WHERE j.updated>j.notified"""
                    ).fetchone()[0]

    return state, checks, delivery_problems, studio_work


def _coverage_problems(targets: list[Target], checks: dict, now: float) -> list[dict]:
    problems = []
    for target in targets:
        for key in _coverage_keys(target, checks):
            healthy, checked = checks.get((target.id, key), (None, None))
            if checked is None:
                status = "missing"
            elif not recent_sample(checked, now, target.interval_seconds):
                status = "stale"
            elif healthy != 1:
                status = "unknown" if healthy is None else "failed"
            else:
                continue
            problems.append({"target": target.id, "check": key, "status": status})
    return problems


def health_report(config: Config) -> dict:
    state, checks, delivery_problems, studio_work = _read_health_data(config)
    now = time.time()
    monitor = monitor_status(state.get("heartbeat"), now)
    problems = []
    targets = [t for t in config.targets if t.enabled]
    if monitor != "running":
        problems.append({"check": "monitor", "status": monitor})
    if not targets:
        problems.append({"check": "targets", "status": "none_enabled"})
    problems.extend(_coverage_problems(targets, checks, now))
    if delayed := verification_problem(Path(config.data_dir), now):
        problems.append(delayed)
    for key, enabled, limit in (
        ("repair_heartbeat", config.repair.enabled, REPAIR_TIMEOUT),
        ("review_heartbeat", state.get("auto_review_since") or state.get("review_work"), REPAIR_TIMEOUT),
        ("last_external_heartbeat", config.heartbeat_url_env, MONITOR_TIMEOUT),
    ):
        if enabled and not recent(state.get(key), now, limit):
            problems.append({"check": key, "status": "stale" if state.get(key) else "missing"})
    if os.getenv("OPSWATCH_RELAY_URL") or "cloud_bridge_heartbeat" in state:
        heartbeat = state.get("cloud_bridge_heartbeat")
        if not recent(heartbeat, now, BRIDGE_TIMEOUT):
            problems.append({"check": "cloud_bridge", "status": "stale" if heartbeat else "missing"})
        if error := state.get("cloud_bridge_last_error"):
            from .safety import RELAY_ACCESS_PROBLEMS

            code = error.get("code") if isinstance(error, dict) else None
            reason = code if isinstance(code, str) and code in RELAY_ACCESS_PROBLEMS else "sync_failed"
            problems.append({"check": "cloud_bridge", "status": reason})
    if failures := state.get("failed_comments"):
        problems.append({"check": "review_delivery", "status": "failed", "count": failures})
    scan = state.get("auto_review_scan")
    if isinstance(scan, dict) and scan.get("since") == state.get("auto_review_since"):
        failed = scan.get("failed")
        if type(failed) is int and failed > 0:
            problems.append({"check": "auto_reviews", "status": "failed", "count": failed})
    if studio_work and not recent(state.get("studio_heartbeat"), now, STUDIO_TIMEOUT):
        status = "stale" if state.get("studio_heartbeat") else "missing"
        problems.append({"check": "studio_heartbeat", "status": status, "count": studio_work})
    if state.get("scans_used"):
        from .security_scan import advisory_status

        worker = worker_advisories(state, now)
        status = worker["status"] if worker else advisory_status()
        if status != "current":
            problems.append({"check": "scan-db", "status": status})
    if state.get("monitor_restart_required"):
        problems.append({"check": "monitor_settings", "status": "restart_required"})
    if config.telegram.enabled and config.telegram.mode == "standalone" and state.get("telegram_unavailable"):
        problems.append({"check": "telegram", "status": "unavailable"})
    if delivery_problems:
        problems.append({"check": "telegram", "status": "delayed", "count": delivery_problems})
    return {
        "status": "attention" if problems else "ok",
        "monitor": monitor,
        "enabled_targets": len(targets),
        "problems": problems,
        **({"review_metrics": state["review_metrics"]} if state.get("review_metrics") else {}),
    }


def health_text(report: dict) -> str:
    lines = [f"OpsWatch {report['status'].upper()} · enabled targets {report['enabled_targets']}"]
    for problem in report["problems"]:
        name = " / ".join(filter(None, (problem.get("target"), problem["check"])))
        count = f" ({problem['count']})" if "count" in problem else ""
        lines.append(f"- {name} · {problem['status'].replace('_', ' ')}{count}")
        if problem["check"] == "verification" and problem["status"] == "deferred":
            lines.append(
                f"  Checks saved. Verification pending for {problem['seconds']}s. "
                "Check database contention and let the monitor retry or run opswatch check."
            )
    return "\n".join(lines)
