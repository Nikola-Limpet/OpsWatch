from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import httpx
import psycopg
from psycopg.rows import dict_row

from .config import Account, Config, Target, secret
from .process import has_more, parse_json, parse_log_page, run
from .railway_auth import saved_account_token
from .redact import redact_text, scrub_sql
from .storage import QUIET_SECONDS, Store
from .types import AccessEvent, Observation


def account_env(provider: str, account: Account) -> dict[str, str]:
    env = os.environ.copy()
    # Prevent a token exported for one account from silently overriding another.
    keys = ("RAILWAY_API_TOKEN", "RAILWAY_TOKEN") if provider == "railway" else ("VERCEL_TOKEN",)
    for key in keys:
        env.pop(key, None)
    if account.token_env:
        env[keys[0]] = secret(account.token_env)
    if provider == "railway":
        if account.cli_user_id and not account.token_env and not account.credentials_path:
            try:
                cli_user = json.loads((Path.home() / ".railway/config.json").read_text())["user"].get("id")
            except (OSError, ValueError, KeyError):
                cli_user = None
            if cli_user != account.cli_user_id:
                raise ValueError("Railway CLI is signed into a different account; reconnect this account")
        env["RAILWAY_CALLER"] = "skill:use-railway@1.3.7"
        env["RAILWAY_AGENT_SESSION"] = "opswatch-local"
    else:
        env["CI"] = "1"
    return env


async def railway_account_env(account: Account, client: httpx.AsyncClient | None = None) -> dict[str, str]:
    env = account_env("railway", account)
    if account.credentials_path:
        if client is None:
            async with httpx.AsyncClient() as connection:
                env["RAILWAY_API_TOKEN"] = await saved_account_token(account.credentials_path, connection)
        else:
            env["RAILWAY_API_TOKEN"] = await saved_account_token(account.credentials_path, client)
    return env


def scope_args(account: Account) -> list[str]:
    return ["--scope", account.scope] if account.scope else []


async def vercel_production_url(account: Account, project: dict) -> str | None:
    domains, cursor = [], None
    for _ in range(20):
        params = {"limit": 100}
        if cursor:
            params["until"] = cursor
        endpoint = f"/v9/projects/{quote(project['name'], safe='')}/domains?{urlencode(params)}"
        result = parse_json(
            await run(
                ["vercel", "api", endpoint, "--raw", *scope_args(account)],
                env=account_env("vercel", account),
                timeout=45,
            )
        )
        domains.extend(result["domains"])
        cursor = result.get("pagination", {}).get("next")
        if not cursor:
            break
    if cursor:
        raise ValueError("Vercel domain inventory exceeded 20 pages")
    project["domains"] = domains
    candidates = sorted(
        {
            domain["name"].lower().rstrip(".")
            for domain in domains
            if domain.get("verified") is True
            and not domain.get("gitBranch")
            and not domain.get("customEnvironmentId")
            and not domain.get("redirect")
            and "*" not in domain["name"]
            and not domain["name"].lower().rstrip(".").endswith(".vercel.app")
            and domain["name"].lower().rstrip(".") != "vercel.app"
        },
        key=lambda name: (name.count("."), name),
    )
    preferred = urlsplit(project.get("latestProductionUrl", "")).hostname
    host = preferred if preferred in candidates else candidates[0] if candidates else None
    return "https://" + host if host else None


def epoch(value) -> float:
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    if isinstance(value, (float, int)):
        while value > 100_000_000_000:
            value /= 1000
        return float(value)
    if isinstance(value, str):
        if value.isdigit():
            return epoch(int(value))
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC).timestamp() if parsed.tzinfo is None else parsed.timestamp()
        except ValueError:
            pass
    return 0


_COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_GITHUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_GIT_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,119}\Z")


def _commit_sha(*values) -> str | None:
    for value in values:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if _COMMIT_SHA.fullmatch(cleaned):
                return cleaned
    return None


def _github_repo(*values) -> str | None:
    for value in values:
        if isinstance(value, str):
            cleaned = value.strip().removesuffix(".git")
            if _GITHUB_REPO.fullmatch(cleaned):
                return cleaned
    return None


def _git_branch(*values) -> str | None:
    for value in values:
        if isinstance(value, str):
            cleaned = value.strip()
            if _GIT_BRANCH.fullmatch(cleaned) and ".." not in cleaned:
                return cleaned
    return None


def _deployment_revision_fields(provider: str, latest: dict) -> dict:
    """Extract only validated revision identifiers from provider deployment metadata."""
    if not isinstance(latest, dict):
        return {}
    meta = latest.get("meta") if isinstance(latest.get("meta"), dict) else {}
    fields = {}
    if provider == "railway":
        sha = _commit_sha(
            meta.get("commitHash"),
            meta.get("commitSha"),
            latest.get("commitHash"),
            latest.get("commitSha"),
        )
        repo = _github_repo(meta.get("repo"), meta.get("repository"), latest.get("repo"))
        branch = _git_branch(meta.get("branch"), latest.get("branch"))
        deployed_at = epoch(latest.get("updatedAt") or latest.get("createdAt"))
        rollback_to = meta.get("rollbackToDeploymentId") or latest.get("rollbackToDeploymentId")
        rollback = bool(
            meta.get("rollback") or rollback_to or str(latest.get("status") or "").upper() == "ROLLED_BACK"
        )
    else:
        sha = _commit_sha(
            meta.get("githubCommitSha"),
            meta.get("gitCommitSha"),
            meta.get("commitSha"),
            latest.get("commitSha"),
        )
        org = meta.get("githubCommitOrg") or meta.get("githubOrg")
        name = meta.get("githubCommitRepo") or meta.get("githubRepo")
        combined = (
            f"{org}/{name}" if isinstance(org, str) and isinstance(name, str) and org and name else None
        )
        repo = _github_repo(combined, meta.get("repo"), meta.get("repository"))
        branch = _git_branch(meta.get("githubCommitRef"), meta.get("gitCommitRef"), meta.get("branch"))
        deployed_at = epoch(latest.get("ready") or latest.get("createdAt") or latest.get("created"))
        rollback_to = meta.get("rollbackToDeploymentId") or latest.get("rollbackToDeploymentId")
        rollback = bool(
            meta.get("rollback") or latest.get("isRollback") or latest.get("rollback") or rollback_to
        )
        deploy_target = latest.get("target")
        if isinstance(deploy_target, str) and deploy_target in {"production", "preview", "staging"}:
            fields["deployment_target"] = deploy_target
    if sha:
        fields["commit_sha"] = sha
    if repo:
        fields["repository"] = repo
    if branch:
        fields["branch"] = branch
    if deployed_at > 0:
        fields["deployed_at"] = deployed_at
    if rollback:
        fields["rollback"] = True
    if isinstance(rollback_to, str) and 1 <= len(rollback_to.strip()) <= 120:
        fields["rollback_to"] = redact_text(rollback_to.strip(), 120)
    return fields


def _flatten_logs(records: list[dict]):
    for record in records:
        children = record.get("logs")
        messages = [c for c in children if isinstance(c, dict)] if isinstance(children, list) else []
        if not messages:
            yield record
        for message in messages:
            yield {**record, **message}


def parse_logs(
    target: Target,
    records: list[dict],
    store: Store,
    *,
    platform_http: bool = False,
    oldest: float | None = None,
    file_position: str | None = None,
    pushed: bool = False,
) -> tuple[list[Observation], list[AccessEvent]]:
    observations, events = [], []
    for index, record in enumerate(_flatten_logs(records)):
        message = str(record.get("message", record.get("MESSAGE", "")))
        nested = record
        if message.startswith("{"):
            try:
                nested = json.loads(message)
            except json.JSONDecodeError:
                pass
        if not isinstance(nested, dict):
            nested = record
        timestamp = epoch(record.get("timestamp", record.get("__REALTIME_TIMESTAMP")))
        timestamp = timestamp or epoch(nested.get("timestamp", nested.get("time")))
        estimated = not timestamp
        timestamp = timestamp or time.time()
        cutoff = oldest if oldest is not None else time.time() - max(600, target.interval_seconds * 3)
        if timestamp < cutoff:
            continue
        # Only platform-produced srcIp or an explicitly trusted normalized access log can block.
        ip = record.get("srcIp") if platform_http else nested.get("client_ip")
        path = record.get("path") if platform_http else nested.get("path", record.get("requestPath"))
        status = (
            record.get("httpStatus")
            if platform_http
            else nested.get("status", record.get("responseStatusCode", 0))
        )
        try:
            status = int(status or 0)
        except (TypeError, ValueError):
            status = 0
        position = f"{file_position}:{index}:" if file_position else ""
        fingerprint = hashlib.sha256((position + json.dumps(record, sort_keys=True)).encode()).hexdigest()
        event_id = str(record.get("requestId", record.get("id", nested.get("event_id", fingerprint))))
        if path:
            events.append(
                AccessEvent(
                    target.id,
                    event_id,
                    timestamp,
                    str(ip) if ip else "",
                    str(path),
                    status,
                    bool(ip) and (platform_http or target.trusted_access_log),
                    pushed=pushed,
                )
            )
        level = str(nested.get("level", record.get("level", ""))).lower()
        postgres_level = re.match(
            r"^\d{4}-\d{2}-\d{2} .*?\[\d+\]\s+(LOG|DEBUG\d?|NOTICE|WARNING|ERROR|FATAL|PANIC):",
            message,
        )
        if postgres_level:
            # Postgres writes routine LOG/checkpoint messages to stderr. Railway may
            # label that stream error even when the database reports normal activity.
            level = {"ERROR": "error", "FATAL": "fatal", "PANIC": "fatal"}.get(
                postgres_level.group(1), "info"
            )
        if level not in {"error", "fatal", "critical"} and status < 500:
            continue
        # Do not drop a pushed failure because the same row was polled first.
        # Access events above still deduplicate by request across both sources.
        stream = "ingest:" if pushed else ""
        seen_key = f"logseen:{target.id}:{stream}{fingerprint}"
        if store.get(seen_key):
            continue
        normalized = re.sub(r"\b[0-9a-f-]{8,}\b|\d+", "?", message[:300])
        condition = json.dumps([normalized, urlsplit(str(path)).path if path else None, status, level])
        key = "log:" + hashlib.sha256(condition.encode()).hexdigest()[:16]
        observations.append(
            Observation(
                target.id,
                key,
                "application error",
                False,
                "Application error in recent logs",
                {
                    "timestamp": timestamp,
                    "timestamp_estimated": estimated,
                    "level": level,
                    "message": redact_text(message, 1200),
                    "path": urlsplit(str(path)).path if path else None,
                    "status": status,
                    "request_id": record.get("requestId") or nested.get("request_id"),
                    "deployment_id": record.get("deploymentId") or nested.get("deployment_id"),
                },
                "critical" if level in {"fatal", "critical"} else "warning",
                True,
                next_step="Inspect the stack trace and recent changes. Use /diagnose for a fix plan.",
                dedup_key=seen_key,
            )
        )
    return observations, events


def _collection_failure(target, error):
    detail = str(error)
    text = detail.lower()
    next_step = "Check CLI login, permissions, network, and this target's settings."
    if target.kind == "railway" and "different account" in text:
        detail = "The Railway CLI is signed into a different account."
        next_step = "Reconnect the configured Railway account. Verify its identity before resuming checks."
    elif target.kind == "railway" and ("session refresh failed" in text or "session has expired" in text):
        detail = "The saved Railway session could not be refreshed."
        next_step = "Check connectivity and reconnect this Railway account if its session has expired."
    elif target.kind == "sentry" and re.search(r"\b403\b", text):
        detail = "Sentry denied issue access (HTTP 403)."
        next_step = "Verify Sentry organization membership and read access to this project's issues."
    elif target.kind == "vercel" and "not a valid project name" in text:
        detail = "The Vercel project could not be found in the selected team."
        next_step = "Check the Vercel team and project name against the configured production domain."
    return Observation(
        target.id,
        "collector",
        "monitoring",
        False,
        "Monitor cannot collect data",
        {"error": redact_text(detail, 800)},
        next_step=next_step,
    )


class Collector:
    def __init__(self, config: Config, store: Store, client: httpx.AsyncClient):
        self.config, self.store, self.client = config, store, client

    def log_window(self, target: Target, key: str) -> tuple[float, float, str]:
        collected = time.time()
        previous = self.store.get(f"log-poll:{target.id}:{key}", collected - QUIET_SECONDS)
        oldest = max(collected - 86400, min(previous, collected) - 120)
        # A large burst can keep a frozen checkpoint over the page limit for a
        # day. Retry the entire quiet window while retaining the gap incident.
        if self.store.db.execute(
            """SELECT 1 FROM checks WHERE target=? AND key=? AND healthy=0
            AND json_extract(evidence,'$.limit') IS NOT NULL""",
            (target.id, key),
        ).fetchone():
            oldest = collected - QUIET_SECONDS
        since = datetime.fromtimestamp(oldest, UTC).isoformat().replace("+00:00", "Z")
        return collected, oldest, since

    def log_result(
        self,
        target: Target,
        key: str,
        count: int,
        collected: float,
        *,
        incomplete: bool = False,
        limit: int = 1000,
    ) -> Observation:
        incomplete = incomplete or count >= limit
        return Observation(
            target.id,
            key,
            "monitoring",
            not incomplete,
            "Log collection incomplete" if incomplete else "Log collection connected",
            {"records": count, "limit": limit},
            immediate=incomplete,
            next_step="Configure push log ingestion for complete high-volume error coverage.",
            checkpoint={} if incomplete else {f"log-poll:{target.id}:{key}": collected},
        )

    async def collect(
        self, target: Target, *, poll_started: float | None = None, clock: int | None = None
    ) -> tuple[list[Observation], list[AccessEvent]]:
        method = getattr(self, target.kind)
        try:
            if target.kind == "postgres":
                observations, events = await self.postgres(target, poll_started=poll_started, clock=clock)
            else:
                observations, events = await method(target)
        except Exception as error:
            observations, events = [_collection_failure(target, error)], []
            # Provider access may have changed. Never send private headers or
            # credentials to a host we could not verify through that provider.
            if target.kind not in {"vercel", "railway"} or not target.url or target.headers_env:
                return observations, events
            url = urlsplit(target.url)
            if "@" in url.netloc or url.query:
                return observations, events
        else:
            observations.append(
                Observation(target.id, "collector", "monitoring", True, "Collector connected")
            )
        # Keep HTTP availability separate from deploy and log coverage. A
        # reachable endpoint does not authorize resolving an unobserved error.
        if target.kind in {"vercel", "railway"} and target.url:
            try:
                observations.extend(await self.health(target))
            except (ValueError, TypeError, OSError, httpx.HTTPError):
                observations.append(
                    Observation(
                        target.id,
                        "http-probe",
                        "monitoring",
                        False,
                        "Health probe could not run",
                        next_step="Check the configured URL and HTTP headers.",
                    )
                )
        return observations, events

    async def health(self, target: Target) -> list[Observation]:
        headers = json.loads(secret(target.headers_env)) if target.headers_env else {}
        started = time.monotonic()
        challenged = False
        try:
            # Do not collect response bodies into incident evidence.
            async with self.client.stream(
                "GET", target.url, headers=headers, timeout=target.timeout_seconds, follow_redirects=True
            ) as response:
                body = bytearray()
                if target.body_contains:
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 256 * 1024:
                            break
                elapsed = round((time.monotonic() - started) * 1000, 1)
                healthy = response.status_code in target.expected_status
                if target.body_contains:
                    healthy = healthy and target.body_contains in body.decode(errors="replace")
                evidence = {
                    "url": target.url,
                    "http_status": response.status_code,
                    "latency_ms": elapsed,
                    "body_check": bool(target.body_contains),
                    "observed_at": time.time(),
                    "response_headers": {
                        key: redact_text(response.headers[key], 160)
                        for key in ("x-vercel-id", "x-request-id", "x-vercel-cache")
                        if key in response.headers
                    },
                }
                challenged = response.headers.get("x-vercel-mitigated") == "challenge"
                if challenged:
                    healthy = None
                    evidence["mitigation"] = "challenge"
        except httpx.HTTPError as error:
            healthy, elapsed = False, 0
            evidence = {"url": target.url, "error": redact_text(str(error), 500)}
        observations = [
            Observation(
                target.id,
                "http",
                "availability",
                healthy,
                "Application is reachable"
                if healthy
                else "Application health cannot be verified"
                if challenged
                else "Application health check failed",
                evidence,
                "critical",
                immediate=not challenged and evidence.get("http_status", 0) >= 500,
                next_step="Check the service logs and dependencies. Use /diagnose for a fix plan.",
            )
        ]
        observations.append(
            Observation(
                target.id,
                "http-latency",
                "performance",
                elapsed <= target.slow_ms if healthy else None,
                "Health endpoint response is slow"
                if healthy and elapsed > target.slow_ms
                else "Health endpoint latency within threshold"
                if healthy
                else "No latency sample",
                {**evidence, "latency_ms": elapsed, "threshold_ms": target.slow_ms},
            )
        )
        observations.append(
            Observation(
                target.id,
                "http-probe",
                "monitoring",
                False if challenged else True if "http_status" in evidence else None,
                "Vercel security challenge prevents health verification"
                if challenged
                else "Health check is not challenged",
                evidence if challenged else {},
                "warning",
                next_step="Allow this monitor through a narrowly scoped WAF rule for its production "
                "health check. The application state is unknown while challenged.",
            )
        )
        return observations

    async def http(self, target: Target):
        return await self.health(target), []

    async def railway(self, target: Target):
        # A monitoring-only login must never become the edge firewall identity.
        # Keep the configured account and the target's project grouping intact.
        account = self.config.account_for(target)
        if target.railway_monitor_cli_user_id:
            account = Account(name=account.name, cli_user_id=target.railway_monitor_cli_user_id)
        env = await railway_account_env(account, self.client)
        context = [
            "--project",
            target.project,
            "--service",
            target.service,
            "--environment",
            target.environment,
        ]
        result = parse_json(
            await run(
                ["railway", "deployment", "list", *context, "--limit", "3", "--json"],
                env=env,
                timeout=target.timeout_seconds,
            )
        )
        rows = result if isinstance(result, list) else result.get("deployments", [])
        latest = rows[0] if rows else {}
        status = latest.get("status", "NO_DEPLOYMENTS")
        failed = status in {"FAILED", "CRASHED", "REMOVED"}
        revision = _deployment_revision_fields("railway", latest)
        observations = [
            Observation(
                target.id,
                "deployment",
                "deployment",
                False if failed else True if status == "SUCCESS" else None,
                f"Latest Railway deployment: {status}",
                {
                    "status": status,
                    "deployment_id": latest.get("id"),
                    "account": target.account,
                    "project": target.project,
                    "environment": target.environment,
                    "service": target.service,
                    **revision,
                },
                "critical" if status == "CRASHED" else "warning",
                immediate=failed,
            )
        ]
        events = []
        if target.logs:
            for http in (False, True):
                log_key = "http-logs" if http else "runtime-logs"
                collected, oldest, since = self.log_window(target, log_key)
                try:
                    if account.cli_user_id and not account.credentials_path and not account.token_env:
                        # Each command reads the active CLI profile independently.
                        env = account_env("railway", account)
                    records, incomplete = parse_log_page(
                        await run(
                            [
                                "railway",
                                "logs",
                                *context,
                                "--json",
                                "--lines",
                                "1000",
                                "--since",
                                since,
                                *(["--http"] if http else []),
                                *([] if http else ["--latest"]),
                            ],
                            env=env,
                            timeout=target.timeout_seconds,
                        )
                    )
                except Exception as error:
                    observations.append(
                        Observation(
                            target.id,
                            "http-logs" if http else "runtime-logs",
                            "monitoring",
                            False,
                            "Railway log collection failed",
                            {"error": redact_text(str(error), 500)},
                        )
                    )
                    continue
                logs, access = parse_logs(target, records, self.store, platform_http=http, oldest=oldest)
                observations.extend(logs)
                events.extend(access)
                observations.append(
                    self.log_result(target, log_key, len(records), collected, incomplete=incomplete)
                )
        return observations, events

    async def vercel(self, target: Target):
        account = self.config.account_for(target)
        env = account_env("vercel", account)
        result = parse_json(
            await run(
                [
                    "vercel",
                    "list",
                    target.project,
                    "--environment",
                    target.environment,
                    "--json",
                    "--limit",
                    "3",
                    *scope_args(account),
                ],
                env=env,
                timeout=target.timeout_seconds,
            )
        )
        rows = result.get("deployments", [])
        latest = rows[0] if rows else {}
        state = latest.get("state", "NO_DEPLOYMENTS")
        revision = _deployment_revision_fields("vercel", latest)
        observations = [
            Observation(
                target.id,
                "deployment",
                "deployment",
                False if state == "ERROR" else True if state == "READY" else None,
                f"Latest Vercel deployment: {state}",
                {
                    "state": state,
                    "deployment_url": latest.get("url"),
                    "deployment_id": latest.get("uid") or latest.get("id"),
                    "project": target.project,
                    "account": target.account,
                    "environment": target.environment,
                    **revision,
                },
                "warning",
                immediate=state == "ERROR",
            )
        ]
        observations.append(
            Observation(
                target.id,
                "health-url",
                "monitoring",
                bool(target.url),
                "Production health URL configured"
                if target.url
                else "Production health URL is not configured",
                {"url": target.url},
                "warning",
                next_step="Set this project's custom production URL. "
                "Deployment and log checks remain active.",
            )
        )
        events = []
        if target.logs:
            collected, oldest, since = self.log_window(target, "runtime-logs")
            try:
                records, incomplete = parse_log_page(
                    await run(
                        [
                            "vercel",
                            "logs",
                            "--project",
                            target.project,
                            "--environment",
                            target.environment,
                            "--since",
                            since,
                            "--limit",
                            "1000",
                            "--json",
                            *scope_args(account),
                        ],
                        env=env,
                        timeout=target.timeout_seconds,
                    )
                )
                logs, events = parse_logs(target, records, self.store, oldest=oldest)
                observations.extend(logs)
                observations.append(
                    self.log_result(target, "runtime-logs", len(records), collected, incomplete=incomplete)
                )
            except Exception as error:
                observations.append(
                    Observation(
                        target.id,
                        "runtime-logs",
                        "monitoring",
                        False,
                        "Vercel log collection failed",
                        {"error": redact_text(str(error), 500)},
                    )
                )
        return observations, events

    async def sentry(self, target: Target):
        result = parse_json(
            await run(
                [
                    "sentry",
                    "issue",
                    "list",
                    f"{target.organization}/{target.project}",
                    "--query",
                    f"environment:{target.environment}",
                    "--period",
                    "24h",
                    "--limit",
                    "1000",
                    "--sort",
                    "date",
                    "--json",
                    "--fresh",
                    "--fields",
                    "id,shortId,title,culprit,count,userCount,lastSeen,level,status,permalink",
                ],
                timeout=target.timeout_seconds,
            )
        )
        rows, incomplete = _issue_page(result)
        observations = []
        collected = time.time()
        previous = self.store.get(f"sentry-poll:{target.id}", collected - QUIET_SECONDS)
        cutoff = max(collected - 86400, previous - 120)
        for issue in rows:
            if not isinstance(issue, dict) or not issue.get("id"):
                incomplete = True
                continue
            last_seen = epoch(issue.get("lastSeen"))
            if not last_seen:
                incomplete = True
                continue
            if last_seen < cutoff:
                continue
            # An unresolved issue remains visible without announcing the same count every poll.
            observations.append(
                Observation(
                    target.id,
                    "sentry:" + str(issue["id"]),
                    "application error",
                    False,
                    str(issue.get("title", "Sentry issue")),
                    {
                        k: issue.get(k)
                        for k in ("shortId", "culprit", "count", "userCount", "lastSeen", "permalink")
                    },
                    "critical" if issue.get("level") == "fatal" else "warning",
                    True,
                    dedup_key=f"sentryseen:{target.id}:{issue['id']}:"
                    f"{issue.get('lastSeen')}:{issue.get('count')}",
                )
            )
        observations.append(
            Observation(
                target.id,
                "issue-coverage",
                "monitoring",
                not incomplete,
                "Sentry issue collection incomplete" if incomplete else "Sentry issue collection complete",
                {"limit": 1000, "records": len(rows)},
                immediate=incomplete,
                next_step="Use push ingestion or narrow the query window to avoid missing issue activity.",
                checkpoint={} if incomplete else {f"sentry-poll:{target.id}": collected},
            )
        )
        return observations, []

    async def postgres(self, target: Target, *, poll_started: float | None = None, clock: int | None = None):
        if clock is None or poll_started is None:
            now, clock = self.store.begin_query_poll(target.id)
            if poll_started is None:
                poll_started = now
        if target.dsn_env:
            dsn = secret(target.dsn_env)
        else:
            output = await run(
                [
                    "neon",
                    "connection-string",
                    target.neon_branch_id,
                    "--project-id",
                    target.neon_project_id,
                    "--database-name",
                    target.neon_database,
                    "--role-name",
                    target.neon_role,
                    "--ssl",
                    "require",
                ],
                timeout=target.timeout_seconds,
            )
            match = re.search(r"postgres(?:ql)?://[^\s\"]+", output)
            if not match:
                raise ValueError("Neon CLI returned no connection string")
            dsn = match.group(0)
        try:
            connection = await psycopg.AsyncConnection.connect(
                dsn,
                connect_timeout=target.timeout_seconds,
                options="-c default_transaction_read_only=on -c statement_timeout=5000",
                row_factory=dict_row,
            )
        except psycopg.OperationalError as error:
            return [
                Observation(
                    target.id,
                    "database",
                    "availability",
                    False,
                    "Database connection failed",
                    {"error": redact_text(str(error), 500)},
                    "critical",
                    immediate=True,
                )
            ], []
        async with connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT 1")
                observations = [
                    Observation(target.id, "database", "availability", True, "Database connected")
                ]
                await cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements')"
                )
                exists = await cursor.fetchone()
                if not next(iter(exists.values())):
                    observations.append(
                        Observation(
                            target.id,
                            "query-statistics",
                            "monitoring",
                            False,
                            "Query statistics extension is not enabled",
                            {"extension": "pg_stat_statements"},
                            next_step="Enable pg_stat_statements with an administrator. Repeat this check.",
                        )
                    )
                    return observations, []
                await cursor.execute("SELECT stats_reset FROM pg_stat_statements_info")
                reset = (await cursor.fetchone())["stats_reset"]
                # Read the optional per-entry reset time without naming a column absent on old extensions.
                await cursor.execute("""SELECT userid::text, dbid::text, queryid::text,
                    toplevel, query, calls, to_jsonb(s)->>'stats_since' AS stats_since,
                    total_exec_time, rows, shared_blks_hit, shared_blks_read
                    FROM pg_stat_statements AS s WHERE dbid=(SELECT oid FROM pg_database
                    WHERE datname=current_database()) AND calls > 0
                    AND query NOT ILIKE '%%pg_stat_statements%%'
                    ORDER BY total_exec_time DESC LIMIT 200""")
                rows = await cursor.fetchall()
                await cursor.execute("SELECT stats_reset FROM pg_stat_statements_info")
                # A reset can leave larger counters even when stats_since is unavailable.
                reset_after_read = (await cursor.fetchone())["stats_reset"]
                if reset is None or reset != reset_after_read:
                    observations.append(
                        Observation(
                            target.id,
                            "query-statistics",
                            "monitoring",
                            None,
                            "Statistics reset during collection. Waiting for a new baseline.",
                        )
                    )
                    return observations, []
        sampled_at = time.time()
        if sampled_at < poll_started:
            # Handle rollback before comparing against the previous sample. The
            # wall clock might catch up again before the next poll starts.
            self.store.invalidate_query_clock(target.id, clock, sampled_at)
            observations.append(
                Observation(
                    target.id,
                    "query-statistics",
                    "monitoring",
                    None,
                    "Clock moved backward during collection. Waiting for a new baseline.",
                )
            )
            return observations, []
        reset = str(reset)
        complete = all(row["queryid"] is not None and row["query"] for row in rows)
        observations.append(
            Observation(
                target.id,
                "query-statistics",
                "monitoring",
                True if complete else None,
                "Query statistics available" if complete else "Some query identities are unavailable",
                {"stats_reset": reset, "sample_limit": 200, "sampled_statements": len(rows)},
            )
        )
        # Retry only local arithmetic, never the database query. If another
        # writer wins again, its baseline remains available to the next poll.
        for _ in range(2):
            previous, previous_time, generation, saved_reset = self.store.query_baseline(target.id)
            if sampled_at < previous_time:
                # An earlier request can finish sampling later than this one.
                break
            deltas = self._query_deltas(
                target,
                rows,
                reset,
                previous,
                sampled_at - previous_time,
                overlap=previous_time >= poll_started,
                saved_reset=saved_reset,
            )
            if deltas is None:
                break
            current, samples, low_volume = deltas
            accepted = self.store.save_query_baseline(
                target.id,
                current,
                sampled_at,
                poll_started,
                low_volume,
                generation=generation,
                reset=reset,
                clock=clock,
            )
            if accepted is not None:
                if accepted:
                    observations.extend(samples)
                break
        return observations, []

    @staticmethod
    def _query_deltas(target, rows, reset, previous, gap, *, overlap, saved_reset):
        query_samples = []
        low_volume = []
        current = {}
        expired = gap > target.interval_seconds * 2 + 30
        # A delayed snapshot can have larger counters from before a reset.
        # Compare database timestamps, independent of client completion order.
        if saved_reset is None and previous:
            saved_reset = next(iter(previous.values()))["reset"]
        if overlap and epoch(reset) < epoch(saved_reset):
            return None
        for row in rows:
            if not row["query"] or row["queryid"] is None:
                continue
            key = f"{row['userid']}:{row['dbid']}:{row['queryid']}:{row.get('toplevel', True)}"
            current[key] = {"calls": row["calls"], "time": row["total_exec_time"], "reset": reset}
            old = previous.get(key)
            if row.get("stats_since") is not None:
                current[key]["stats_since"] = str(row["stats_since"])
            if old and current[key].get("stats_since") != old.get("stats_since"):
                if overlap and epoch(current[key].get("stats_since")) < epoch(old.get("stats_since")):
                    return None
                current[key]["baseline_reset"] = True
                continue
            if not old or old["reset"] != reset:
                continue
            calls = row["calls"] - old["calls"]
            elapsed = row["total_exec_time"] - old["time"]
            # Without per-statement epochs, higher counters could belong to a
            # delayed pre-reset read. Let a non-overlapping poll measure them.
            if overlap and row.get("stats_since") is None and (calls or elapsed):
                return None
            if calls < 0 or elapsed < 0:
                # Completion order need not match the order of database reads.
                # Within one epoch a regressing overlap may be an older snapshot.
                if overlap:
                    return None
                # An individual statement can reset without a reset of the whole extension.
                current[key]["baseline_reset"] = True
                continue
            if expired or not calls:
                continue
            enough_calls = calls >= target.min_query_calls
            mean = round(elapsed / calls, 2)
            samples = query_samples if enough_calls else low_volume
            samples.append(
                Observation(
                    target.id,
                    "query:" + key,
                    "query performance",
                    mean <= target.slow_ms if enough_calls else None,
                    "Below minimum calls for alert evaluation"
                    if not enough_calls
                    else "Query exceeds interval average threshold"
                    if mean > target.slow_ms
                    else "Query interval average within threshold",
                    {
                        "query_id": row["queryid"],
                        "query": scrub_sql(row["query"]),
                        "interval_calls": calls,
                        "min_query_calls": target.min_query_calls,
                        "interval_mean_ms": mean,
                        "interval_total_ms": round(elapsed, 2),
                        "threshold_ms": target.slow_ms,
                    },
                    "warning",
                    True,
                    next_step="Use /diagnose to review indexes, joins, and N+1 queries. "
                    "Validate EXPLAIN on a test branch.",
                )
            )
        # A statement may have appeared or been evicted. Without a newer
        # reset, neither snapshot proves which set of statements is current.
        if overlap and epoch(reset) <= epoch(saved_reset) and previous.keys() != current.keys():
            return None
        return current, query_samples, low_volume

    async def server(self, target: Target):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", target.ssh_host):
            raise ValueError("use a fixed SSH config alias without options")

        async def remote(argv):
            return await run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target.ssh_host, shlex.join(argv)],
                timeout=target.timeout_seconds,
            )

        observations, events = [], []
        if target.logs and target.units:
            collected, oldest, _ = self.log_window(target, "log-coverage")
            largest, incomplete = 0, False
        for unit in target.units:
            state = (
                await remote(["systemctl", "show", "--property=ActiveState", "--value", "--", unit])
            ).strip()
            observations.append(
                Observation(
                    target.id,
                    "unit:" + unit,
                    "availability",
                    state == "active",
                    f"systemd {unit}: {state}",
                    {"unit": unit, "state": state},
                    "critical",
                )
            )
            if target.logs:
                records, partial = parse_log_page(
                    await remote(
                        [
                            "journalctl",
                            "--unit",
                            unit,
                            "--since",
                            f"@{int(oldest)}",
                            "--lines",
                            "200",
                            "--output=json",
                            "--no-pager",
                        ]
                    )
                )
                largest = max(largest, len(records))
                incomplete |= partial
                logs, access = parse_logs(target, records, self.store, oldest=oldest)
                observations.extend(logs)
                events.extend(access)
        if target.logs and target.units:
            # Each journal has its own limit. A single truncated unit leaves a gap.
            observations.append(
                self.log_result(target, "log-coverage", largest, collected, incomplete=incomplete, limit=200)
            )
        for container in target.containers:
            state = parse_json(
                await remote(["docker", "inspect", "--format", "{{json .State}}", "--", container])
            )
            healthy = (
                state.get("Running", False) and state.get("Health", {}).get("Status", "healthy") == "healthy"
            )
            observations.append(
                Observation(
                    target.id,
                    "docker:" + container,
                    "availability",
                    healthy,
                    f"Docker container {container}",
                    {
                        "container": container,
                        "status": state.get("Status"),
                        "health": state.get("Health", {}).get("Status"),
                        "exit_code": state.get("ExitCode"),
                    },
                    "critical",
                )
            )
        return observations, events

    async def logfile(self, target: Target):
        saved = self.store.get(f"file:{target.id}", {})
        records, position, cursor, complete = read_log_chunk(Path(target.log_path), saved)
        observations, events = parse_logs(
            target,
            records,
            self.store,
            file_position=position,
            oldest=time.time() - max(QUIET_SECONDS, target.interval_seconds * 3),
        )
        observations.append(
            Observation(
                target.id,
                "file-cursor",
                "monitoring",
                True if complete else None,
                "Log file read" if complete else "Log file read incomplete",
                checkpoint={f"file:{target.id}": cursor},
            )
        )
        return observations, events


def _issue_page(result) -> tuple[list, bool]:
    rows = result if isinstance(result, list) else result.get("data", result.get("issues"))
    if not isinstance(rows, list):
        raise ValueError("Sentry returned no issue list")
    incomplete = len(rows) >= 1000 or (isinstance(result, dict) and has_more(result))
    return rows, incomplete


def _parse_file_lines(content: bytes) -> tuple[list[dict], bool]:
    text = content.decode(errors="replace")
    try:
        records, incomplete = parse_log_page(text)
        return records, incomplete or "\ufffd" in text
    except ValueError:
        return [], True


def _read_file_bytes(path: Path, saved: dict, limit: int):
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        offset = saved.get("offset", max(0, stat.st_size - limit // 2))
        rotated = saved.get("inode", stat.st_ino) != stat.st_ino or stat.st_size < offset
        if rotated:
            offset = 0
        stream.seek(offset)
        return stat, offset, rotated, stream.read(limit)


def read_log_chunk(path: Path, saved: dict) -> tuple[list[dict], str, dict, bool]:
    limit = 512 * 1024
    stat, offset, rotated, data = _read_file_bytes(path, saved, limit)
    generation = saved.get("generation", 0) + int(rotated)
    position = f"{stat.st_ino}:{generation}:{offset}"
    end = data.rfind(b"\n") + 1
    # Keep a partial last line for the next read. Skip an oversized line in
    # bounded chunks until the next newline, recording that coverage was lost.
    skipping = (not saved and offset > 0) or (not rotated and saved.get("skipping", False))
    oversized = end == 0 and len(data) == limit
    content = data[:end]
    if skipping:
        content = content.partition(b"\n")[2]
    records, incomplete = _parse_file_lines(content)
    now = time.time()
    gap = now if rotated or skipping or oversized or incomplete else saved.get("gap")
    cursor = {
        "inode": stat.st_ino,
        "generation": generation,
        "offset": offset + (limit if oversized else end),
    }
    if oversized or (skipping and not end):
        cursor["skipping"] = True
    if gap is not None and now - gap < QUIET_SECONDS:
        cursor["gap"] = gap
    return records, position, cursor, "gap" not in cursor and offset + end == stat.st_size


async def discover(config: Config, providers: list[str]) -> tuple[list[Target], dict]:
    targets, inventory = [], {"discovered_at": time.time(), "providers": {}, "errors": {}}
    if "railway" in providers:
        for account in config.railway_accounts:
            try:
                projects = parse_json(
                    await run(
                        ["railway", "list", "--json"], env=await railway_account_env(account), timeout=45
                    )
                )
                inventory["providers"][f"railway:{account.name}"] = []
                for project in projects:
                    envs = [e["node"] for e in project.get("environments", {}).get("edges", [])]
                    services = [s["node"] for s in project.get("services", {}).get("edges", [])]
                    inventory["providers"][f"railway:{account.name}"].append(
                        {
                            "id": project["id"],
                            "name": project["name"],
                            "environments": envs,
                            "services": services,
                        }
                    )
                    for environment in envs:
                        for service in services:
                            targets.append(
                                Target(
                                    id=f"rw-{account.name}-{service['id'][:8]}-{environment['id'][:8]}",
                                    name=f"{project['name']} / {service['name']} / {environment['name']}",
                                    kind="railway",
                                    account=account.name,
                                    project=project["id"],
                                    environment=environment["id"],
                                    service=service["id"],
                                    enabled=environment["name"] == "production",
                                    interval_seconds=120,
                                    logs=True,
                                )
                            )
            except Exception as error:
                inventory["errors"][f"railway:{account.name}"] = redact_text(str(error))
    if "vercel" in providers:
        for account in config.vercel_accounts:
            try:
                projects, next_page = [], None
                for _ in range(20):
                    result = parse_json(
                        await run(
                            [
                                "vercel",
                                "project",
                                "ls",
                                "--json",
                                "--limit",
                                "100",
                                *scope_args(account),
                                *(["--next", str(next_page)] if next_page else []),
                            ],
                            env=account_env("vercel", account),
                            timeout=45,
                        )
                    )
                    projects.extend(result["projects"])
                    next_page = result.get("pagination", {}).get("next")
                    if not next_page:
                        break
                if next_page:
                    raise ValueError("Vercel inventory exceeded 20 pages; scope accounts more narrowly")
                inventory["providers"][f"vercel:{account.name}"] = projects
                for project in projects:
                    try:
                        url = await vercel_production_url(account, project)
                    except Exception as error:
                        url = None
                        inventory["errors"][f"vercel:{account.name}:{project['name']}"] = redact_text(
                            str(error)
                        )
                    targets.append(
                        Target(
                            id=f"vc-{account.name}-{project['name']}",
                            name=project["name"],
                            kind="vercel",
                            account=account.name,
                            project=project["name"],
                            url=url,
                            enabled=bool(url),
                            interval_seconds=120,
                            logs=True,
                        )
                    )
            except Exception as error:
                inventory["errors"][f"vercel:{account.name}"] = redact_text(str(error))
    if "sentry" in providers:
        try:
            organizations = parse_json(await run(["sentry", "org", "list", "--json"], timeout=45))
            inventory["providers"]["sentry"] = []
            for org in organizations:
                result = parse_json(
                    await run(
                        [
                            "sentry",
                            "project",
                            "list",
                            org["slug"] + "/",
                            "--json",
                            "--limit",
                            "100",
                            "--fields",
                            "id,slug,name",
                        ],
                        timeout=45,
                    )
                )
                rows = result if isinstance(result, list) else result.get("data", result.get("projects", []))
                for project in rows:
                    inventory["providers"]["sentry"].append({"organization": org["slug"], **project})
                    targets.append(
                        Target(
                            id=f"sn-{org['slug']}-{project['slug']}",
                            name=f"Sentry / {project['slug']}",
                            kind="sentry",
                            organization=org["slug"],
                            project=project["slug"],
                            interval_seconds=120,
                        )
                    )
        except Exception as error:
            inventory["errors"]["sentry"] = redact_text(str(error))
    if "neon" in providers:
        try:
            result = parse_json(await run(["neon", "projects", "list", "--output", "json"], timeout=45))
            inventory["providers"]["neon"] = [
                {k: p.get(k) for k in ("id", "name", "region_id", "pg_version")}
                for p in result.get("projects", [])
            ]
            for project in result.get("projects", []):
                env_name = "NEON_" + re.sub(r"[^A-Z0-9]", "_", project["name"].upper()) + "_DATABASE_URL"
                targets.append(
                    Target(
                        id="pg-" + project["id"],
                        name=f"Neon / {project['name']}",
                        kind="postgres",
                        dsn_env=env_name,
                        enabled=False,
                        interval_seconds=300,
                        slow_ms=200,
                    )
                )
        except Exception as error:
            inventory["errors"]["neon"] = redact_text(str(error))
    return targets, inventory
