"""Local monitoring dashboard with explicit, protected manual repair actions."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from fastapi import FastAPI, Request
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse

from .cloud_relay import read_json, read_review, read_scan
from .cloud_store import RelayError
from .config import Config
from .favicons import Favicons
from .formatting import incident_markup, next_step_text
from .health import (
    REPAIR_TIMEOUT,
    STUDIO_TIMEOUT,
    applicable,
    monitor_status,
    periodic,
    recent,
    recent_sample,
    worker_advisories,
)
from .nightly_links import attach_threads
from .outcomes import outcomes
from .redact import sanitize
from .repair_feedback import check_label
from .repairs import Repairs, missing_failure_evidence, requires_local_review, reviewable_outcome
from .repository_scans import RepositoryScans
from .review_feedback import attach_assessments, save_assessment, valid_assessment
from .review_fixes import REVIEW_REF, ReviewFixes, fix_snapshot
from .review_metrics import attach_metrics
from .reviews import PullRequests, review_snapshot
from .selection import projects, refresh_selection, set_selection
from .storage import Store, retry_write
from .studio_api import read_studio_action
from .verification import load_read_only_timelines, valid_sha
from .web_assets import SPA_PATHS, frontend_asset, frontend_page

ASSETS = Path(__file__).with_name("dashboard_assets")


def provider_name(target) -> str:
    if target.kind == "postgres" and target.neon_project_id:
        return "Neon"
    return {"http": "HTTP", "postgres": "PostgreSQL", "logfile": "Log file"}.get(
        target.kind, target.kind.capitalize()
    )


def repair_capability(item, config: Config) -> dict:
    target = next((t for t in config.targets if t.id == item["target"] and t.enabled), None)
    reason = ""
    if not config.repair.enabled:
        reason = "Repairs are disabled in this workspace."
    elif item["kind"] in {"monitoring", "security"}:
        reason = "This incident needs configuration or security review. Start an agent investigation."
    elif missing_failure_evidence(item):
        reason = missing_failure_evidence(item)
    elif not target or not target.repair_repo:
        reason = (
            "No verified repository is mapped. Configure a repository mapping before starting a code repair."
        )
    return {"available": not reason, "reason": reason}


def _public_review_details(job: dict) -> dict:
    reviews = job.get("reviews")
    if not isinstance(reviews, list):
        return {}
    fields = ("role", "round", "verdict", "summary", "findings", "security")
    details = {
        "reviews": [
            {key: review[key] for key in fields if key in review}
            for review in reviews
            if isinstance(review, dict)
        ]
    }
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", str(job.get("commit_sha"))):
        details["commit_sha"] = job["commit_sha"]
    return details


def public_review_fix(job: dict) -> dict:
    """Share progress and the result of a PR fix, without its full local review reports."""
    public = public_repair(job)
    fields = ("id", "status", "summary", "error", "updated", "review_round", "check_count", "failed_check")
    result = {key: public[key] for key in fields if key in public}
    if note := job.get("review_note"):
        result["review_note"] = sanitize(note)
    if job["status"] == "pushed":
        result["commit_url"] = f"https://github.com/{job['github']}/commit/{job['commit_sha']}"
    return result


def public_repair(job: dict) -> dict:
    details = _public_review_details(job)
    if isinstance(job.get("checks"), list):
        details["check_count"] = len(job["checks"])
    elif type(job.get("check_count")) is int:
        details["check_count"] = job["check_count"]
    if check := job.get("failed_check"):
        details["failed_check"] = check_label(check)
    if error := job.get("error"):
        # Command output and absolute paths can identify the local account or
        # include arguments that are not known to the general secret scrubber.
        if re.search(r"\bexited -?\d+|(?:^|\s)/|[A-Za-z]:\\|[\r\n]", str(error)) or (
            check and details["failed_check"] != check
        ):
            error = "The worker stopped at this step. Inspect the local repair log for details."
        details["error"] = error
    if job["status"] in {"closed", "interrupted"} or requires_local_review(job):
        details["reviewable"] = reviewable_outcome(job)
        if not job.get("destination"):
            details["legacy_destination"] = True
    if merge_sha := valid_sha(job.get("merge_commit_sha")):
        details["merge_commit_sha"] = merge_sha
    if type(job.get("merged_at")) in (int, float) and job["merged_at"] > 0:
        details["merged_at"] = job["merged_at"]
    return sanitize(
        {
            "id": job["id"],
            "incident": job["incident"],
            "status": job["status"],
            "summary": job.get("summary") or "",
            "pr_url": job.get("pr_url"),
            "updated": job["updated"],
            **details,
            **{
                key: job[key]
                for key in (
                    "review_round",
                    "blocked_phase",
                    "interrupted_phase",
                    "retry_of",
                    "retried_by",
                    "prior_pr",
                    "superseded_by",
                )
                if job.get(key)
            },
        }
    )


def incident_record(row, config: Config) -> dict:
    item = dict(row)
    item["evidence"] = json.loads(item["evidence"])
    item["ref"] = f"OW-{item['id']:04d}"
    item["repair"] = repair_capability(item, config)
    item["next_step"] = next_step_text(item["next_step"])
    markup = incident_markup(item, config) or {}
    item["links"] = [
        button for buttons in markup.get("inline_keyboard", []) for button in buttons if "url" in button
    ]
    return sanitize(item)


def _worker_status(heartbeat, now, timeout=REPAIR_TIMEOUT):
    status = "stale" if heartbeat else "not_started"
    if recent(heartbeat, now, timeout):
        status = "running"
    return {"status": status, "last_cycle": heartbeat}


def _reviews_with_fixes(config, db):
    review_data = review_snapshot(config, db)
    fixes = fix_snapshot(config, db, review_data["pr_reviews"])
    for item in review_data["pr_reviews"]:
        if fix := fixes.get(item["id"]):
            item["fix"] = {**fix, "job": fix["job"] and public_review_fix(fix["job"])}
    return review_data


def _recent_repairs(db, config, targets, incidents):
    if not targets or not db.execute("SELECT 1 FROM sqlite_master WHERE name='repair_jobs'").fetchone():
        return [], []
    repairs, repair_incidents = [], []
    placeholders = ",".join("?" for _ in targets)
    rows = db.execute(
        "WITH visible AS (SELECT r.*, i.target, i.title FROM repair_jobs r "
        "JOIN incidents i ON r.incident=printf('OW-%04d',i.id) "
        f"WHERE i.target IN ({placeholders})) "
        "SELECT * FROM visible WHERE status NOT IN "
        "('blocked','cancelled','superseded','merged','closed') "
        "OR id IN (SELECT id FROM visible ORDER BY updated DESC LIMIT 100) "
        "ORDER BY updated DESC",
        tuple(targets),
    )
    for row in rows:
        repairs.append(
            {
                **public_repair(Repairs.decode(row)),
                "target": row["target"],
                "service": sanitize(targets[row["target"]].name),
                "title": sanitize(row["title"]),
            }
        )
    visible = {item["ref"] for item in incidents}
    missing = {job["incident"] for job in repairs} - visible
    if missing:
        refs = ",".join("?" for _ in missing)
        repair_incidents = [
            incident_record(row, config)
            for row in db.execute(
                f"SELECT * FROM incidents WHERE printf('OW-%04d',id) IN ({refs})",
                tuple(missing),
            )
        ]
    return repairs, repair_incidents


def _recent_investigations(db, targets):
    if not targets or not db.execute("SELECT 1 FROM sqlite_master WHERE name='studio_jobs'").fetchone():
        return []
    investigations = []
    placeholders = ",".join("?" for _ in targets)
    rows = db.execute(
        "WITH visible AS (SELECT j.*, i.target, i.title FROM studio_jobs j "
        "JOIN incidents i ON CASE WHEN json_valid(j.document) THEN "
        "json_extract(j.document,'$.incident_ref')=printf('OW-%04d',i.id) "
        "AND json_type(j.document,'$.session_id')='text' END "
        f"WHERE i.target IN ({placeholders})) "
        "SELECT * FROM visible WHERE status IN ('queued','running') "
        "OR id IN (SELECT id FROM visible ORDER BY updated DESC LIMIT 100) ORDER BY updated DESC",
        tuple(targets),
    )
    for row in rows:
        job = json.loads(row["document"])
        investigations.append(
            sanitize(
                {
                    "id": row["id"],
                    "incident": job["incident_ref"],
                    "session_id": job["session_id"],
                    "status": row["status"],
                    "summary": job.get("summary") or job.get("error") or "",
                    "updated": row["updated"],
                    "title": row["title"],
                    "service": targets[row["target"]].name,
                }
            )
        )
    return investigations


def _query_history(db, targets):
    # Older monitor databases have only the latest interval.
    if not targets or not db.execute("SELECT 1 FROM sqlite_master WHERE name='query_history'").fetchone():
        return {}
    trends = {}
    for point in db.execute(
        "SELECT target,key,bucket,round(total_ms/calls,2) AS mean FROM query_history "
        "WHERE bucket > ? ORDER BY bucket",
        (time.time() - 86400,),
    ):
        if point["target"] in targets:
            trends.setdefault((point["target"], point["key"]), []).append([point["bucket"], point["mean"]])
    return trends


def _service_queries(service, trends):
    for check in service["checks"]:
        if check["kind"] != "query performance":
            continue
        query = {**check, "name": service["name"]}
        history = trends.get((service["id"], check["key"]))
        if history:
            query["history"] = history
        yield query


def _observations(target, checks, now, live):
    observations = []
    for row in checks:
        if row["target"] == target.id and applicable(target, row["key"]):
            check = dict(row)
            check["evidence"] = json.loads(check["evidence"])
            check["stale"] = not live or not recent_sample(check["checked"], now, target.interval_seconds)
            observations.append(sanitize(check))
    return observations


def _service_status(live, observations, scheduled, active):
    if not observations:
        return "unknown"
    if not live:
        return "stale"
    if active or any(r["healthy"] == 0 and not r["stale"] for r in observations):
        return "critical" if any(i["severity"] == "critical" for i in active) else "warning"
    if not scheduled or any(r["stale"] for r in scheduled):
        return "stale"
    if any(r["healthy"] is None for r in scheduled):
        return "unknown"
    return "healthy"


def _service_snapshot(target, checks, open_items, now, live):
    observations = _observations(target, checks, now, live)
    scheduled = [r for r in observations if periodic(r)]
    active = [i for i in open_items if i["target"] == target.id]
    sample = next(
        (
            r
            for r in observations
            if r["key"] == "http"
            and not r["stale"]
            and r["healthy"] is not None
            and isinstance(r["evidence"].get("latency_ms"), (int, float))
            and r["evidence"]["latency_ms"] > 0
        ),
        None,
    )
    parsed = urlsplit(target.url or "")
    app_url = (
        f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme in {"https", "http"} and not parsed.username and not parsed.password
        else None
    )
    return {
        "id": target.id,
        "name": sanitize(target.name),
        "kind": target.kind,
        "provider": provider_name(target),
        "account": sanitize(target.account),
        "environment": sanitize(
            target.environment_name or (target.environment if len(target.environment) < 30 else "production")
        ),
        "status": _service_status(live, observations, scheduled, active),
        "checked": max((r["checked"] for r in scheduled), default=None),
        "latency_ms": sample["evidence"]["latency_ms"] if sample and live else None,
        "threshold_ms": target.slow_ms,
        "url": app_url,
        "favicon": "/favicons/" + target.id,
        "auto_repair_mapped": bool(target.repair_repo),
        "open_incidents": len(active),
        "checks": observations,
    }


def _project_groups(config, services):
    active = {service["id"]: service for service in services}
    groups = []
    for project in projects(config):
        entries = []
        for target in project["targets"]:
            entries.append(
                {
                    **active.get(
                        target.id,
                        {
                            "id": target.id,
                            "name": sanitize(target.name),
                            "provider": provider_name(target),
                            "status": "disabled",
                            "environment": sanitize(target.environment_name or target.environment),
                            "latency_ms": None,
                            "threshold_ms": target.slow_ms,
                            "checked": None,
                            "favicon": None,
                            "open_incidents": 0,
                            "checks": [],
                        },
                    ),
                    "enabled": target.enabled,
                }
            )
        groups.append(
            {
                "id": project["id"],
                "name": sanitize(project["name"]),
                "enabled_count": sum(t.enabled for t in project["targets"]),
                "services": entries,
            }
        )
    return groups


def snapshot(config: Config, *, include_nightly: bool = False, include_feedback: bool = False) -> dict:
    refresh_selection(config)
    targets = {t.id: t for t in config.targets if t.enabled}
    trends = {}
    checks, incidents, open_items, heartbeat, repairs = [], [], [], None, []
    worker_heartbeat = None
    state = {}
    investigations = []
    repair_incidents = []
    now = time.time()
    database = Path(config.data_dir).resolve() / "opswatch.sqlite3"
    if database.exists():
        # A separate read-only connection per request coexists with the running monitor.
        # Do not construct Store here: its constructor creates tables and changes file modes.
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            review_data = _reviews_with_fixes(config, db)
            state = {
                key: json.loads(value)
                for key, value in db.execute(
                    "SELECT name,value FROM state WHERE name IN "
                    "('heartbeat','repair_heartbeat','review_heartbeat','studio_heartbeat','scan_advisories',"
                    "'monitor_restart_required','telegram_unavailable')"
                )
            }
            heartbeat = state.get("heartbeat")
            worker_heartbeat = state.get("repair_heartbeat")
            checks = [dict(r) for r in db.execute("SELECT * FROM checks") if r["target"] in targets]
            trends = _query_history(db, targets)
            open_items = [
                dict(r)
                for r in db.execute("SELECT target,severity FROM incidents WHERE status='open'")
                if r["target"] in targets
            ]
            placeholders = ",".join("?" for _ in targets)
            if targets:
                rows = db.execute(
                    f"SELECT * FROM incidents WHERE target IN ({placeholders}) AND status='open' "
                    "UNION ALL SELECT * FROM ("
                    f"SELECT * FROM incidents WHERE target IN ({placeholders}) AND status='resolved' "
                    "ORDER BY updated DESC LIMIT 200) ORDER BY updated DESC",
                    (*targets, *targets),
                )
                incidents = [incident_record(r, config) for r in rows]
            repairs, repair_incidents = _recent_repairs(db, config, targets, incidents)
            if targets:
                timelines, verifications = load_read_only_timelines(
                    db,
                    config,
                    [*incidents, *repair_incidents],
                    now,
                    repair_ids=[job["id"] for job in repairs],
                )
                for item in (*incidents, *repair_incidents):
                    if timeline := timelines.get(item["ref"]):
                        item["timeline"] = timeline
                for job in repairs:
                    if verification := verifications.get(job["id"]):
                        job["verification"] = verification
            investigations = _recent_investigations(db, targets)
            if include_nightly:
                attach_threads(db, repairs, review_data["pr_reviews"])
            if include_feedback:
                attach_assessments(db, review_data["pr_reviews"])
                attach_metrics(db, review_data["pr_reviews"])
    else:
        review_data = review_snapshot(config, None)
    monitor = monitor_status(heartbeat, now)
    live = monitor == "running"
    services, queries = [], []
    for target in targets.values():
        service = _service_snapshot(target, checks, open_items, now, live)
        services.append(service)
        queries.extend(_service_queries(service, trends))
    order = {"critical": 0, "warning": 1, "unknown": 2, "stale": 3, "healthy": 4}
    services.sort(key=lambda s: (order[s["status"]], s["name"].lower()))
    summary = {
        "total": len(services),
        "healthy": sum(s["status"] == "healthy" for s in services),
        "attention": sum(s["status"] in {"critical", "warning"} for s in services),
        "unknown": sum(s["status"] in {"unknown", "stale"} for s in services),
        "open_incidents": len(open_items),
    }
    return {
        "generated_at": now,
        "timezone": config.timezone,
        "monitor": {
            "status": monitor,
            "last_cycle": heartbeat,
            "restart_required": bool(state.get("monitor_restart_required")),
        },
        "repair_worker": _worker_status(worker_heartbeat, now),
        "review_worker": {
            **_worker_status(state.get("review_heartbeat"), now),
            "advisories": worker_advisories(state, now),
        },
        # The same limit as studio_snapshot, so two pages never disagree.
        "studio_worker": _worker_status(state.get("studio_heartbeat"), now, STUDIO_TIMEOUT),
        "summary": summary,
        "services": services,
        "projects": _project_groups(config, services),
        "selection_editable": config._source_path is not None,
        "incidents": incidents,
        "incidents_limit": 200,
        "queries": sorted(queries, key=lambda q: q["checked"], reverse=True),
        "repairs": repairs,
        **review_data,
        "investigations": investigations,
        "repair_incidents": repair_incidents,
        "automation": {
            "auto_fix": config.repair.enabled and config.repair.auto_fix,
            "daily_limit": config.repair.max_per_day,
            "notifications": config.telegram.notifications,
            "telegram_enabled": config.telegram.enabled,
            "telegram_unavailable": bool(
                config.telegram.enabled
                and config.telegram.mode == "standalone"
                and state.get("telegram_unavailable")
            ),
            "warning_after_seconds": config.telegram.warning_after_seconds,
        },
    }


def application(config: Config) -> FastAPI:
    icons = Favicons(config)
    action_token = secrets.token_urlsafe(32)

    def authorized(request):
        return request.headers.get(
            "origin"
        ) == f"{request.url.scheme}://{request.url.netloc}" and secrets.compare_digest(
            request.headers.get("X-OpsWatch-CSRF", "").encode(), action_token.encode()
        )

    async def favicon(request: Request):
        from starlette.responses import Response

        icon = await icons.get(request.path_params["target_id"])
        if not icon:
            return Response(status_code=404, headers={"Cache-Control": "private, max-age=3600"})
        return Response(
            icon.data,
            media_type=icon.content_type,
            headers={
                "Cache-Control": "private, max-age=86400",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
            },
        )

    async def overview(request: Request):
        return frontend_page(ASSETS, action_token)

    async def csrf(request: Request):
        # The development server injects this same-origin token into its HTML.
        # The production page already receives it in frontend_page().
        return JSONResponse({"token": action_token})

    async def asset(request: Request):
        return frontend_asset(ASSETS, request.path_params["name"])

    async def state(request: Request):
        try:
            data = snapshot(config, include_nightly=True, include_feedback=True)
            return JSONResponse({**data, "local_outcomes": True})
        except sqlite3.Error:
            return JSONResponse(
                {"error": "Monitor data is temporarily unavailable. Try refreshing."}, status_code=503
            )

    async def outcome_report(request: Request):
        days = request.query_params.get("days", "7")
        if days not in {"7", "30"}:
            return JSONResponse({"error": "Choose a 7 or 30 day window."}, status_code=400)
        try:
            return JSONResponse(await asyncio.to_thread(outcomes, config, int(days)))
        except (OSError, sqlite3.Error):
            return JSONResponse({"error": "Local outcomes are temporarily unavailable."}, status_code=503)

    async def assess_finding(request: Request):
        if not authorized(request):
            return JSONResponse(
                {"error": "Reload the local dashboard before rating a finding."}, status_code=403
            )
        try:
            body = await read_json(request, 256)
            if not valid_assessment(body):
                return JSONResponse({"error": "Choose a valid finding and rating."}, status_code=400)
            refresh_selection(config)
            if not await retry_write(save_assessment, config, body, max_attempts=6, threaded=True):
                return JSONResponse(
                    {"error": "This review or rating changed. Refresh before rating it."}, status_code=409
                )
            return JSONResponse({"decision": body["decision"]})
        except RelayError as error:
            return JSONResponse({"error": str(error)}, status_code=error.status)
        except (sqlite3.Error, OSError, ValueError):
            return JSONResponse({"error": "Could not save this rating locally."}, status_code=503)

    async def evidence(request: Request):
        refresh_selection(config)
        ref = request.path_params["ref"]
        if not ref.startswith("OW-") or not ref[3:].isascii() or not ref[3:].isdigit() or len(ref) > 20:
            return JSONResponse({"error": "Incident not found"}, status_code=404)
        path = Path(config.data_dir).resolve() / "opswatch.sqlite3"
        if path.exists():
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                    db.row_factory = sqlite3.Row
                    row = db.execute("SELECT * FROM incidents WHERE id=?", (int(ref[3:]),)).fetchone()
                    if row and any(t.id == row["target"] and t.enabled for t in config.targets):
                        record = incident_record(row, config)
                        timelines, _ = load_read_only_timelines(
                            db, config, [record], time.time(), include_summaries=False
                        )
                        if timeline := timelines.get(record["ref"]):
                            record["timeline"] = timeline
                        return JSONResponse(record)
            except sqlite3.Error:
                return JSONResponse({"error": "Monitor data is temporarily unavailable."}, status_code=503)
        return JSONResponse({"error": "Incident not found"}, status_code=404)

    async def start_fix(request: Request):
        refresh_selection(config)
        if not authorized(request):
            return JSONResponse(
                {"error": "Reload this local dashboard before starting a fix."}, status_code=403
            )
        ref = request.path_params["ref"]
        if not ref.startswith("OW-") or not ref[3:].isascii() or not ref[3:].isdigit() or len(ref) > 20:
            return JSONResponse({"error": "Incident not found"}, status_code=404)
        if not (Path(config.data_dir) / "opswatch.sqlite3").exists():
            return JSONResponse({"error": "No recorded incident is available."}, status_code=404)
        try:
            with closing(Store(config.data_dir)) as store:
                item = store.incident(ref)
                if not item or not any(t.id == item["target"] and t.enabled for t in config.targets):
                    return JSONResponse({"error": "Incident not found"}, status_code=404)
                capability = repair_capability(item, config)
                if not capability["available"]:
                    return JSONResponse({"error": capability["reason"]}, status_code=409)
                return JSONResponse(
                    public_repair(Repairs(config, store).enqueue(ref, "dashboard")), status_code=202
                )
        except ValueError as error:
            return JSONResponse({"error": sanitize(str(error))}, status_code=409)
        except sqlite3.Error:
            return JSONResponse(
                {"error": "Repair queue is temporarily unavailable. Try again."}, status_code=503
            )

    async def start_review_fix(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "Reload the dashboard before starting a fix."}, status_code=403)
        ref = request.path_params["ref"]
        if not REVIEW_REF.fullmatch(ref):
            return JSONResponse({"error": "Review not found"}, status_code=404)
        try:
            # The request names only a saved review. Code, findings and branch come from local state.
            if await read_json(request, 128, allow_empty=True):
                return JSONResponse({"error": "Supply no options with this request."}, status_code=400)
            refresh_selection(config)
            with closing(Store(config.data_dir)) as store:
                job = ReviewFixes(config, store).enqueue(ref, "dashboard")
            return JSONResponse(public_review_fix(job), status_code=202)
        except RelayError as error:
            return JSONResponse({"error": str(error)}, status_code=error.status)
        except ValueError as error:
            return JSONResponse({"error": sanitize(str(error))}, status_code=409)
        except (sqlite3.Error, OSError):
            return JSONResponse({"error": "Fix queue is temporarily unavailable."}, status_code=503)

    async def review(request: Request):
        if not authorized(request):
            return JSONResponse(
                {"error": "Reload the dashboard before requesting a review."}, status_code=403
            )
        try:
            repository, payload = await read_review(request)
            refresh_selection(config)
            with closing(Store(config.data_dir)) as store:
                job = PullRequests(config, store).enqueue(repository, payload["number"])
            return JSONResponse(job, status_code=202)
        except RelayError as error:
            return JSONResponse({"error": str(error)}, status_code=error.status)
        except ValueError as error:
            return JSONResponse({"error": sanitize(str(error))}, status_code=409)
        except (sqlite3.Error, OSError):
            return JSONResponse({"error": "Review queue is temporarily unavailable."}, status_code=503)

    async def scan(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "Reload the dashboard before requesting a scan."}, status_code=403)
        try:
            repository = await read_scan(request)
            refresh_selection(config)
            with closing(Store(config.data_dir)) as store:
                job = RepositoryScans(PullRequests(config, store)).enqueue(repository)
            return JSONResponse(job, status_code=202)
        except RelayError as error:
            return JSONResponse({"error": str(error)}, status_code=error.status)
        except ValueError as error:
            return JSONResponse({"error": sanitize(str(error))}, status_code=409)
        except (sqlite3.Error, OSError):
            return JSONResponse({"error": "Scan queue is temporarily unavailable."}, status_code=503)

    async def monitoring(request: Request):
        if not authorized(request):
            return JSONResponse(
                {"error": "Reload this local dashboard before changing monitoring."}, status_code=403
            )
        try:
            body = await request.body()
            if len(body) > 128:
                raise ValueError
            data = json.loads(body)
            if not isinstance(data, dict) or set(data) != {"enabled"} or type(data["enabled"]) is not bool:
                raise ValueError
        except (ValueError, TypeError):
            return JSONResponse({"error": "Supply an enabled value of true or false."}, status_code=400)
        try:
            changed = set_selection(
                config, request.url.path.split("/")[2], request.path_params["identity"], data["enabled"]
            )
            return JSONResponse({"enabled": data["enabled"], "targets": changed})
        except KeyError:
            return JSONResponse({"error": "Project or service not found."}, status_code=404)
        except (ValueError, yaml.YAMLError):
            return JSONResponse(
                {"error": "Configuration is invalid. Check its settings before changing monitoring."},
                status_code=409,
            )
        except OSError:
            return JSONResponse(
                {"error": "Could not save monitoring settings. Check configuration file permissions."},
                status_code=503,
            )

    async def studio_state(request: Request):
        from .studio import studio_snapshot

        try:
            return JSONResponse(studio_snapshot(config))
        except (sqlite3.Error, OSError, ValueError):
            return JSONResponse({"error": "Agent workspace is temporarily unavailable."}, status_code=503)

    async def studio_action(request: Request):
        from .studio import Studio

        if not authorized(request):
            return JSONResponse(
                {"error": "Reload the dashboard before changing the agent workspace."}, status_code=403
            )
        try:
            action, payload, identity = await read_studio_action(request)
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        try:
            with closing(Store(config.data_dir)) as store:
                result = Studio(config, store).dispatch(action, payload, identity)
            return JSONResponse(result, status_code=202 if "job" in result else 200)
        except KeyError:
            return JSONResponse({"error": "The requested agent record was not found."}, status_code=404)
        except ValueError as error:
            return JSONResponse({"error": sanitize(str(error))}, status_code=409)
        except (sqlite3.Error, OSError):
            return JSONResponse({"error": "Could not save the agent workspace. Try again."}, status_code=503)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        from .studio import StudioWorker

        stop = asyncio.Event()
        worker = asyncio.create_task(StudioWorker(config).supervise(stop))
        try:
            yield
        finally:
            stop.set()
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=5)
            except TimeoutError:
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker

    app = FastAPI(
        title="OpsWatch API",
        version="0.2.0",
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])],
    )
    for path in SPA_PATHS:
        app.add_api_route(path, overview, methods=["GET"], include_in_schema=False)
    for path, endpoint, methods in [
        ("/assets/{name:path}", asset, ["GET"]),
        ("/favicons/{target_id}", favicon, ["GET"]),
        ("/api/snapshot", state, ["GET"]),
        ("/api/outcomes", outcome_report, ["GET"]),
        ("/api/reviews/feedback", assess_finding, ["POST"]),
        ("/api/csrf", csrf, ["GET"]),
        ("/api/incidents/{ref}", evidence, ["GET"]),
        ("/api/incidents/{ref}/fix", start_fix, ["POST"]),
        ("/api/reviews", review, ["POST"]),
        ("/api/reviews/{ref}/fix", start_review_fix, ["POST"]),
        ("/api/scans", scan, ["POST"]),
        ("/api/services/{identity}/monitoring", monitoring, ["POST"]),
        ("/api/projects/{identity}/monitoring", monitoring, ["POST"]),
        ("/api/studio", studio_state, ["GET"]),
        ("/api/studio/actions", studio_action, ["POST"]),
    ]:
        app.add_api_route(path, endpoint, methods=methods, response_model=None)

    async def headers(request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault(
            "Content-Security-Policy",
            (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                "connect-src 'self'; object-src 'none'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            ),
        )
        return response

    app.add_middleware(BaseHTTPMiddleware, dispatch=headers)
    return app
