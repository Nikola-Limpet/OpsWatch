from __future__ import annotations

import asyncio
import fcntl
import logging
import signal
import sqlite3
import time
from pathlib import Path

import httpx

from .agent import Agent
from .config import Config, Target
from .connectors import Collector
from .health import MONITOR_TIMEOUT, recent
from .redact import redact_text
from .security import Security
from .selection import refresh_selection
from .storage import QUIET_KINDS, QUIET_SECONDS, Store, retry_write
from .telegram import Telegram
from .types import Observation
from .verification_delay import clear_verified, defer_verification, pending_verification

log = logging.getLogger("opswatch")

EVENT_COVERAGE = {
    "railway": {"runtime-logs", "http-logs"},
    "vercel": {"runtime-logs"},
    "sentry": {"issue-coverage"},
    "server": {"log-coverage"},
    "logfile": {"file-cursor"},
}
COVERAGE_KEYS = {"collector"}.union(*EVENT_COVERAGE.values())


def complete_event_poll(target: Target, items: list[Observation]) -> bool:
    required = EVENT_COVERAGE.get(target.kind)
    if not required or (target.kind in {"railway", "vercel", "server"} and not target.logs):
        return False
    if target.kind == "server" and not target.units:
        return False
    # A working health or deployment probe says nothing about event collection.
    # Require every relevant stream in this poll, including both Railway log sources.
    seen = set()
    for item in items:
        if item.target == target.id and item.kind == "monitoring" and item.key in COVERAGE_KEYS:
            if item.healthy is not True:
                return False
            seen.add(item.key)
    return "collector" in seen and required <= seen


def poll_covers_source(target: Target, incident) -> bool:
    if incident["source"]:
        return incident["source"] == target.kind
    # Sentry keys identify a polled issue. Older log and scan rows on a target
    # shared with a push producer have no reliable source attribution.
    if incident["key"].startswith("sentry:"):
        return target.kind == "sentry" and incident["kind"] == "application error"
    return target.kind != "sentry" and not target.ingest_secret_env


def _database_busy(error: Exception) -> bool:
    return isinstance(error, sqlite3.OperationalError) and getattr(error, "sqlite_errorcode", 0) & 0xFF in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    }


class Service:
    def __init__(self, config: Config, store: Store, client: httpx.AsyncClient):
        self.config, self.store, self.client = config, store, client
        self.collector = Collector(config, store, client)
        self.security = Security(config, store, client)
        self.agent = Agent(config, store)
        self.telegram = Telegram(config, store, client, self.agent) if config.telegram.enabled else None
        self.stopped = asyncio.Event()
        self.semaphore = asyncio.Semaphore(config.concurrency)
        self.auto_lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self.daemon = False
        self.next_check = {}
        self.verification_deferred: set[str] = set()
        self._verified_version: int | None = None
        self._next_verification = 0.0
        self.enabled_targets = {t.id for t in config.targets if t.enabled}
        self.background: set[asyncio.Task] = set()

    async def check_target(self, target):
        async with self.semaphore:
            refresh_selection(self.config)
            if not target.enabled:
                return
            for alert in self.security.pending_alerts(target):
                refresh_selection(self.config)
                if not target.enabled:
                    return
                # Apply the normal diagnosis rules to fresh polled detections.
                # Ingest, stale or incomplete evidence stays alert-only.
                last = alert.evidence.get("last_request")
                fresh = (
                    isinstance(last, (int, float))
                    and time.time() - self.config.policy.scan_window_seconds <= last <= time.time() + 30
                    and alert.evidence.get("source") not in ("ingest", "unknown")
                )
                self._record_item(alert, allow_diagnosis=fresh)
            if target.kind == "postgres":
                poll_started, clock = self.store.begin_query_poll(target.id)
                items, events = await self.collector.collect(target, poll_started=poll_started, clock=clock)
            else:
                poll_started, clock = time.time(), 0
                items, events = await self.collector.collect(target)
            refresh_selection(self.config)
            if not target.enabled:
                return
            for event in events:
                refresh_selection(self.config)
                if not target.enabled:
                    return
                item = await self.security.inspect(target, event)
                if item:
                    items.append(item)
            if not self._observe_items(target, items):
                return
            self._confirm_quiet(target, items, poll_started, clock)
            # Collection and observation have committed. Contention during verification must
            # never cause another provider call, even if the monitor stops during a retry.
            self.next_check[target.id] = time.monotonic() + target.interval_seconds
            try:
                await retry_write(self._verify, target.id, max_attempts=6)
            except sqlite3.OperationalError as error:
                if not _database_busy(error):
                    raise
                self.verification_deferred.add(target.id)
                defer_verification(self.store.directory, one_shot=not self.daemon)
                log.warning("verification_deferred: %s checks saved, verification database busy", target.id)
            else:
                self.verification_deferred.discard(target.id)
        if self.telegram and not self.daemon:
            async with self.delivery_lock:
                await self.telegram.deliver()

    def _verify(self, target_id: str | None = None):
        from .verification import VerificationTracker

        # The monitor's connection belongs to the event loop. Return it before sleeping so
        # other collectors can progress and cancellation never changes their lock timeout.
        db = self.store.db
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute("PRAGMA busy_timeout=0")
            VerificationTracker(self.config, self.store).reconcile(target_id=target_id)
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")

    async def _verify_changes(self):
        # Target polls already verify their own observations. React to commits by
        # other connections (e.g. a newly merged PR) and periodically re-evaluate
        # time-based evidence and same-connection events even on an idle database.
        pending = pending_verification(self.store.directory)
        version = self.store.db.execute("PRAGMA data_version").fetchone()[0]
        now = time.monotonic()
        if (
            not pending
            and not self.verification_deferred
            and self._verified_version == version
            and now < self._next_verification
        ):
            return
        try:
            await retry_write(self._verify, max_attempts=6)
        except sqlite3.OperationalError as error:
            if not _database_busy(error):
                raise
            defer_verification(self.store.directory, one_shot=not self.daemon)
            if self.daemon:
                raise
            log.warning("verification_deferred: checks saved, verification database busy")
            return
        clear_verified(self.store.directory, pending)
        # Keep the pre-read version so a concurrent commit still triggers another pass.
        self._verified_version = version
        self._next_verification = now + 30
        self.verification_deferred.clear()

    def _record_item(self, item: Observation, *, allow_diagnosis: bool = True):
        diagnose = allow_diagnosis and self.config.agent.auto_diagnose and self.telegram is not None
        notification = self.store.observe(item, self.config, include_escalation=diagnose)
        if notification:
            log.info("%s %s %s", notification["ref"], notification["event"], notification["title"])
            if diagnose and (notification["event"] == "opened" or notification.get("first_escalation")):
                task = asyncio.create_task(self.auto_diagnose(notification))
                self.background.add(task)
                task.add_done_callback(self.background.discard)

    def _observe_items(self, target: Target, items: list[Observation]) -> bool:
        for item in items:
            refresh_selection(self.config)
            if not target.enabled:
                return False
            if target.ingest_secret_env and item.kind in QUIET_KINDS:
                item.evidence["source"] = target.kind
            self._record_item(item)
        refresh_selection(self.config)
        if not target.enabled:
            return False
        self.store.observe(
            Observation(target.id, "processing", "monitoring", True, "Alert processing connected"),
            self.config,
        )
        refresh_selection(self.config)
        return target.enabled

    def _confirm_quiet(self, target: Target, items: list[Observation], poll_started: float, clock: int):
        if target.kind == "postgres":
            self.store.observe_query_poll(target, items, self.config, poll_started, clock=clock)
            return
        if complete_event_poll(target, items):
            for incident in self.store.quiet_candidates(target.id, poll_started - QUIET_SECONDS):
                if not poll_covers_source(target, incident):
                    continue
                refresh_selection(self.config)
                if not target.enabled:
                    return
                self.store.observe(
                    Observation(
                        target.id,
                        incident["key"],
                        incident["kind"],
                        True,
                        f"No matching events in the last {QUIET_SECONDS // 60} minutes",
                        {"quiet_seconds": QUIET_SECONDS},
                    ),
                    self.config,
                    quiet_candidate=incident,
                )
        else:
            self.store.interrupt_quiet(target.id)

    async def auto_diagnose(self, incident):
        from .notifications import Notifications

        refresh_selection(self.config)
        target = next((t for t in self.config.targets if t.id == incident["target"]), None)
        if (target and not target.enabled) or not Notifications(self.config, self.store).diagnoses(incident):
            return
        async with self.auto_lock:
            refresh_selection(self.config)
            if target and not target.enabled:
                return
            recent = self.store.get("auto_diagnosed:" + incident["target"], 0)
            if time.time() - recent < 1200:
                return
            used = self.store.db.execute(
                "SELECT count(*) FROM agent_runs WHERE created>?", (time.time() - 3600,)
            ).fetchone()[0]
            if used >= self.config.agent.max_per_hour:
                return
            try:
                related = [row for row in self.store.incidents(50) if row["target"] == incident["target"]]
                result = await self.agent.diagnose_result(
                    "Suggest a fix for this incident and its related alerts.",
                    {"incident": incident, "related_incidents": related},
                )
                refresh_selection(self.config)
                current = self.store.incident(incident["ref"])
                if (
                    result.status != "success"
                    or (target and not target.enabled)
                    or not current
                    or current["status"] != "open"
                ):
                    return
                from .formatting import text_message

                await self.telegram.send(
                    text_message(f"Agent suggestion for {incident['ref']}\n{result.text}")
                )
                self.store.set("auto_diagnosed:" + incident["target"], time.time())
            except Exception as error:
                log.warning("Automatic diagnosis: %s", redact_text(str(error), 300))

    async def cycle(self, all_targets: bool = False):
        refresh_selection(self.config)
        enabled = {t.id for t in self.config.targets if t.enabled}
        for identity in enabled - self.enabled_targets:
            self.next_check.pop(identity, None)
            self.store.interrupt_quiet(identity)
        self.enabled_targets = enabled
        targets = [
            t
            for t in self.config.targets
            if t.enabled and (all_targets or self.next_check.get(t.id, 0) <= time.monotonic())
        ]
        if targets:
            results = await asyncio.gather(*(self.check_target(t) for t in targets), return_exceptions=True)
            for target, result in zip(targets, results, strict=True):
                refresh_selection(self.config)
                if not target.enabled:
                    continue
                if self.daemon and _database_busy(result):
                    log.warning("Monitor database busy. Retrying %s next cycle.", target.id)
                    continue
                if isinstance(result, Exception):
                    self.next_check[target.id] = time.monotonic() + target.interval_seconds
                    log.error("%s collection failed: %s", target.id, redact_text(str(result), 300))
                    self.store.interrupt_quiet(target.id)
                    self.store.observe(
                        Observation(
                            target.id,
                            "processing",
                            "monitoring",
                            False,
                            "Monitor could not process this target",
                            {"error": redact_text(str(result), 600)},
                            immediate=True,
                            next_step="Check monitoring logs and collection permissions. "
                            "Application state is unknown.",
                        ),
                        self.config,
                    )
        # A later one-shot check can also settle a delay from a previous process.
        if all_targets and not self.daemon and not self.verification_deferred:
            if pending_verification(self.store.directory):
                await self._verify_changes()
        if self.telegram and not self.daemon:
            await self.telegram.deliver()

    async def external_heartbeat(self):
        from .config import secret

        if not self.config.heartbeat_url_env:
            return
        now = time.time()
        last = self.store.get("last_external_heartbeat_attempt") or self.store.get("last_external_heartbeat")
        if recent(last, now, 60):
            return
        # Rate-limit failures too, keeping the last success separate for the health report.
        self.store.set("last_external_heartbeat_attempt", now)
        try:
            response = await self.client.get(secret(self.config.heartbeat_url_env), timeout=10)
            response.raise_for_status()
            self.store.set("last_external_heartbeat", time.time())
        except Exception as error:
            log.warning("External heartbeat failed: %s", type(error).__name__)

    async def _serve_telegram(self, *, polling=False):
        backoff = 2
        while not self.stopped.is_set():
            try:
                if polling:
                    await self.telegram.poll(self.stopped)
                    if self.stopped.is_set():
                        return
                    raise RuntimeError("Telegram polling exited")
                await self.telegram.deliver()
                delay = backoff = 2
            except Exception as error:
                log.warning(
                    "Telegram %s failed (%s)", "poll" if polling else "delivery", type(error).__name__
                )
                if polling:
                    try:
                        self.telegram.polling_unavailable(True)
                    except sqlite3.Error as db_error:
                        log.warning("Telegram status write failed (%s)", type(db_error).__name__)
                delay = max(backoff, getattr(error, "retry_after", 0))
                backoff = min(60, backoff * 2)
            try:
                await asyncio.wait_for(self.stopped.wait(), delay)
            except TimeoutError:
                pass

    async def run(self):
        # One local poller and monitor per data directory; MCP readers may coexist.
        lock_file = (Path(self.config.data_dir) / "monitor.lock").open("w")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            raise RuntimeError("OpsWatch is already running for this data directory") from None
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stopped.set)
        tasks = []
        try:
            if self.config.ingest.enabled:
                import uvicorn

                from .ingest import application

                server = uvicorn.Server(
                    uvicorn.Config(
                        application(self),
                        host=self.config.ingest.host,
                        port=self.config.ingest.port,
                        log_level="warning",
                        access_log=False,
                    )
                )
                tasks.append(asyncio.create_task(server.serve()))
            self.daemon = True
            if self.telegram:
                tasks.append(asyncio.create_task(self._serve_telegram()))
                if self.config.telegram.mode == "standalone":
                    tasks.append(asyncio.create_task(self._serve_telegram(polling=True)))
            log.info(
                "Monitoring %s targets; policy dry_run=%s",
                sum(t.enabled for t in self.config.targets),
                self.config.policy.dry_run,
            )
            previous = time.monotonic()
            while not self.stopped.is_set():
                for task in tasks:
                    if task.done():
                        task.result()
                try:
                    now = time.monotonic()
                    # Resume a sleeping laptop with immediate checks, and record the monitoring gap.
                    if now - previous > MONITOR_TIMEOUT:
                        self.next_check.clear()
                        self.store.audit("monitor", "monitoring_gap", {"seconds": round(now - previous)})
                    previous = now
                    await self.cycle()
                    needs_restart = self.config._monitor_restart_required
                    if needs_restart != self.store.get("monitor_restart_required", False):
                        self.store.set("monitor_restart_required", needs_restart)
                    # A one-shot check also collects observations but cannot establish loop liveness.
                    self.store.set("heartbeat", time.time())
                    await self._verify_changes()
                    await self.external_heartbeat()
                    if self.store.get("last_prune", 0) < time.time() - 3600:
                        self.store.prune(self.config.retention_days, targets=self.config.targets)
                        self.store.set("last_prune", time.time())
                except sqlite3.OperationalError as error:
                    if not _database_busy(error):
                        raise
                    log.warning("Monitor database busy. Retrying on the next cycle.")
                try:
                    await asyncio.wait_for(self.stopped.wait(), 2)
                except TimeoutError:
                    pass
        finally:
            self.daemon = False
            for task in [*tasks, *self.background]:
                task.cancel()
            await asyncio.gather(*tasks, *self.background, return_exceptions=True)
            lock_file.close()
