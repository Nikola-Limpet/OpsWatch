"""Outbound dashboard synchronization; monitoring and repair execution stay local."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import gzip
import hashlib
import json
import logging
import math
import os
import re
import signal
import sqlite3
import time
from pathlib import Path
from uuid import UUID

import httpx
import yaml

from .cloud_store import COMMAND_LIFETIME, READ_RESULT_RETENTION, valid_review_command, valid_scan_command
from .config import Config, load_config, relay_origin, secret
from .dashboard import public_repair, public_review_fix, snapshot
from .favicons import Favicons
from .redact import display_text
from .repairs import RUNNING, Repairs
from .repository_scans import QUEUE_FULL, RepositoryScans, relay_scan
from .review_fixes import FIX_ERRORS, REVIEW_REF, ReviewFixes
from .reviews import PullRequests
from .safety import RELAY_ACCESS_PROBLEMS, relay_access_problem, relay_probe_headers, vercel_sso_challenge
from .selection import set_selection
from .storage import Store, retry_write
from .studio_protocol import READ_ACTIONS, validate_action

log = logging.getLogger(__name__)
REQUEST_LIMIT = 4 * 1024 * 1024
COMMAND_CLOCK_SKEW = 30
ACCESS_CHECK_SECONDS = 60
ACCESS_TIMEOUT = 6
SYNC_PAUSED = "Cloud sync paused. %s"
REPAIR_ERRORS = {
    "Review the latest repair locally before retrying.": (
        "Review the latest repair in Agent work. A local review is required before retrying."
    ),
    "Daily repair-job limit reached; monitoring continues": (
        "Daily repair limit reached. Monitoring continues. Check Agent work before trying again."
    ),
    "Repairs are not enabled": "Repairs are disabled in the local configuration.",
    "Cannot verify saved repair settings or repairs are disabled": (
        "Check that local repair settings are valid and repairs are enabled."
    ),
    "Use /fix OW-0001 with an incident ID from /incidents": (
        "Incident not found. Refresh Incidents before requesting a repair."
    ),
    "No repair repository is mapped to this target. Use /repos, then /fix OW-0001 REPOSITORY_ID.": (
        "Check that monitoring is enabled and a repair repository is mapped to this service."
    ),
    "Unknown repair repository. Use /repos.": "Check the service's repair repository mapping.",
    "This monitoring/security incident needs configuration review; use /diagnose": (
        "This incident needs configuration review. Investigate it in Agent Studio."
    ),
    "Original error evidence is unavailable. Wait for another failure before starting a repair.": (
        "Original error evidence is unavailable. Wait for another failure before starting a repair."
    ),
    "Incident changed. Check the incident reference and try again.": (
        "Incident changed. Check the incident reference and try again."
    ),
}
# Only these exact, static messages can cross the boundary. Exceptions can
# otherwise contain provider responses, environment values or local paths.
ACTION_ERRORS = FIX_ERRORS | frozenset(
    {
        "Daily PR review limit reached",
        QUEUE_FULL,
        "Choose a repository mapped to an enabled service",
        "Choose a repository owned by the configured account",
        "The problem revision changed. Reload before saving.",
        "Preferences changed. Reload their current revision before saving.",
        "This session already has queued or running agent work.",
        "The agent queue is full. Try again after existing work finishes.",
        "The selected service or project scope is no longer configured.",
        "The incident or its monitored service is no longer available.",
        "This incident or its monitored service is no longer available.",
        "Original failure evidence is unavailable for this incident.",
        "Restore the archived session before sending a message.",
        "The source report must complete before an improvement review.",
        "The source report scope must match the requested improvement scope.",
        "The agent result exceeded the cloud page size. Use a smaller page.",
        "The saved session detail exceeds the cloud response limit.",
        "The saved record exceeds the cloud detail limit.",
        "Session was not found.",
        "Report was not found.",
        "Agent job was not found.",
        "Only failed or interrupted jobs can be retried.",
        "The saved request is incomplete. Start a new session.",
        "A newer request already covers this work. Open the latest result.",
        "The original scope is unavailable. Start a new session.",
    }
)


def _display_data(value):
    """Repair text in existing SQLite records too, without altering local history."""
    if isinstance(value, str):
        return display_text(value)
    if isinstance(value, dict):
        return {display_text(str(key)): _display_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_display_data(item) for item in value]
    return value


def encoded(payload: dict) -> bytes:
    return json.dumps(payload, allow_nan=False).encode()


def _valid_studio_command(target: str, payload: dict) -> bool:
    if target != "workspace" or set(payload) != {"action", "payload"}:
        return False
    try:
        validate_action(payload["action"], payload["payload"])
    except (TypeError, ValueError):
        return False
    return True


def relay_snapshot(config: Config, *, share_checks: bool = True) -> dict | None:
    value = snapshot(config)
    if "repository_scans" in value:
        value["repository_scans"] = [relay_scan(scan) for scan in value["repository_scans"]]
    if config is not None:
        from .studio import studio_snapshot

        value["studio"] = studio_snapshot(config)
    # Older relays cannot reconstruct project detail from service checks.
    # Only use the smaller representation after the relay advertises support.
    value = _display_data(value)
    if share_checks:
        checks = {item["id"]: item.get("checks") for item in value.get("services", [])}
        for project in value.get("projects", []):
            for item in project.get("services", []):
                if item.get("checks") and item["checks"] == checks.get(item["id"]):
                    item.update(checks=[], checks_from_service=True)
    # Query samples are newest first. Bound their collection even when the
    # entries are small enough to fit the byte limit.
    if len(value.get("queries", [])) > 5000:
        value["queries"] = value["queries"][:5000]
        value["history_limited"] = True
    if len(encoded(value)) <= REQUEST_LIMIT // 2:
        return value

    def compact(item):
        if isinstance(item, dict):
            return {
                key: (
                    {"notice": "Large evidence omitted from cloud view; inspect locally."}
                    if key == "evidence" and len(encoded({key: entry})) > 2048
                    else compact(entry)
                )
                for key, entry in item.items()
            }
        if isinstance(item, list):
            return [compact(entry) for entry in item]
        return item[:2000] + "…" if isinstance(item, str) and len(item) > 2000 else item

    # Retain recent trends before allowing optional history to displace whole queries.
    for query in value.get("queries", []):
        if "history" in query:
            query["history"] = query["history"][-12:]
    value = compact(value)
    value["history_limited"] = True
    while len(encoded(value)) > REQUEST_LIMIT // 2:
        protected = {
            "incidents": lambda item: item.get("status") == "open",
            "repairs": lambda item: (
                item.get("status") not in {"blocked", "cancelled", "closed", "merged", "superseded"}
                or (
                    item.get("status") == "merged"
                    and (item.get("verification") or {}).get("status") != "verified"
                )
            ),
            "investigations": lambda item: item.get("status") in {"queued", "running"},
            "repository_scans": lambda item: item.get("status") in {"queued", "preparing", "scanning"},
            "pr_reviews": lambda item: (
                item.get("status") in {"queued", "reviewing"}
                or item.get("comment_status") == "pending"
                or ((item.get("fix") or {}).get("job") or {}).get("status") in RUNNING | {"queued"}
            ),
            "queries": lambda item: False,
        }
        changed = False
        # Old event samples also live in each service. Trimming only the
        # separate query list cannot keep an active workspace within budget.
        # Keep every periodic check and all recent signals, including failures.
        services = list(value.get("services", []))
        for project in value.get("projects", []):
            services.extend(project.get("services", []))
        for service in services:
            observations = service.get("checks", [])
            history = sorted(
                (
                    item
                    for item in observations
                    if item.get("stale")
                    and item.get("kind") in {"application error", "security", "query performance"}
                ),
                key=lambda item: item.get("checked") or 0,
            )
            if history:
                omitted = {id(item) for item in history[: (len(history) + 1) // 2]}
                service["checks"] = [item for item in observations if id(item) not in omitted]
                changed = True
        for key, keep in protected.items():
            records = value.get(key, [])
            history = [item for item in records if not keep(item)]
            if history:
                retained = {id(item) for item in history[: len(history) // 2]}
                value[key] = [item for item in records if keep(item) or id(item) in retained]
                changed = True
        if not changed:
            # Keep the last cloud snapshot stale rather than claim an incomplete inventory is fresh.
            log.warning("Cloud snapshot exceeds its size budget; inspect local dashboard")
            return None
    return value


def command_id(value) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


class CloudBridge:
    def __init__(
        self,
        config: Config,
        store: Store,
        *,
        client: httpx.AsyncClient | None = None,
        anonymous_transport: httpx.AsyncBaseTransport | None = None,
        clock=time.time,
        url: str | None = None,
        token: str | None = None,
        bypass_token: str | None = None,
        publish_icons: bool = True,
    ):
        self.config, self.store, self.client, self.clock = config, store, client, clock
        self.origin = relay_origin(url if url is not None else secret("OPSWATCH_RELAY_URL"))
        self.url = self.origin + "/api/bridge/sync"
        self.anonymous_transport = anonymous_transport
        self.access_checked: float | None = None
        self.exposure = store.get("cloud_bridge_exposure")
        bridge_token = token if token is not None else secret("OPSWATCH_RELAY_BRIDGE_TOKEN")
        self.headers = {
            "Authorization": "Bearer " + bridge_token,
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
        }
        bypass = bypass_token if bypass_token is not None else os.environ.get("OPSWATCH_RELAY_BYPASS_TOKEN")
        if bypass:
            self.headers["x-vercel-protection-bypass"] = bypass
        self.publish_icons = publish_icons
        self.favicons = Favicons(
            config.model_copy(update={"targets": [t for t in config.targets if t.enabled]})
        )
        self.icon_task: asyncio.Task | None = None
        self.next_icons = 0.0
        self.icons: dict[str, dict] = {}
        self.icon_hashes: dict[str, str] = {}
        self.next_snapshot = 0.0
        self.share_checks = False
        self.settings_invalid = False
        self.active_until = 0.0
        self.stop = asyncio.Event()
        with self.store.db:
            self.store.db.execute("""CREATE TABLE IF NOT EXISTS cloud_bridge_commands (
                id TEXT PRIMARY KEY, result TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
                discard_after REAL
            )""")
            columns = {row[1] for row in self.store.db.execute("PRAGMA table_info(cloud_bridge_commands)")}
            if "discard_after" not in columns:
                self.store.db.execute("ALTER TABLE cloud_bridge_commands ADD COLUMN discard_after REAL")

    def current_config(self, *, display_only=False) -> Config:
        if self.config._source_path:
            try:
                latest = load_config(self.config._source_path)
            except (OSError, ValueError, yaml.YAMLError):
                if not display_only:
                    raise
                if not self.settings_invalid:
                    log.warning("Invalid local settings. Only the last valid view is available.")
                    self.next_snapshot = 0
                self.settings_invalid = True
                return self.config
            if Path(latest.data_dir).resolve() != Path(self.config.data_dir).resolve():
                raise ValueError("Local data directory changed; restart the cloud bridge")
            if self.settings_invalid:
                self.next_snapshot = 0
                self.settings_invalid = False
            self.config = latest
        return self.config

    def pending_results(self) -> list[dict]:
        self.prune_read_results()
        batch, size = [], 0
        for row in self.store.db.execute(
            "SELECT result FROM cloud_bridge_commands WHERE acknowledged=0 ORDER BY rowid LIMIT 50"
        ):
            result = _display_data(json.loads(row[0]))
            size += len(encoded(result)) + 2
            # Leave space for the snapshot, envelope and JSON delimiters.
            if batch and size > REQUEST_LIMIT // 2 - 256:
                break
            batch.append(result)
        return batch

    def prune_read_results(self):
        with self.store.db:
            self.store.db.execute("DELETE FROM cloud_bridge_commands WHERE discard_after<=?", (self.clock(),))

    def save_result(self, result: dict, discard_after=None):
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO cloud_bridge_commands(id,result,acknowledged,discard_after) VALUES (?,?,0,?) "
                "ON CONFLICT(id) DO UPDATE SET result=excluded.result,acknowledged=0,"
                "discard_after=COALESCE(cloud_bridge_commands.discard_after,excluded.discard_after)",
                (result["id"], json.dumps(_display_data(result), allow_nan=False), discard_after),
            )

    def process_command(self, command) -> tuple[bool, bool]:
        if not isinstance(command, dict) or not (identity := command_id(command.get("id"))):
            return False, False
        self.prune_read_results()
        row = self.store.db.execute(
            "SELECT result FROM cloud_bridge_commands WHERE id=?", (identity,)
        ).fetchone()
        if row:
            # A lost acknowledgment may cause an already completed command to be leased again.
            self.save_result(json.loads(row[0]))
            return True, False
        result = {"id": identity, "result": None, "error": "Invalid or expired command."}
        valid = False
        discard_after = None
        try:
            valid = self.valid_command(command)
        except (TypeError, ValueError, OverflowError):
            pass
        if valid:
            if command["kind"] == "studio" and command["payload"]["action"] in READ_ACTIONS:
                discard_after = command["expires_at"] + READ_RESULT_RETENTION
            # Persist before side effects. A crash in the narrow execution window must never replay
            # a mutation; the dashboard can report the uncertain result and let the owner review.
            result["error"] = "Local execution was interrupted; review local state before retrying."
            self.save_result(result, discard_after)
            try:
                config = self.current_config()
                if command["kind"] == "fix" and REVIEW_REF.fullmatch(command["target"]):
                    result["result"] = public_review_fix(
                        ReviewFixes(config, self.store).enqueue(command["target"], "cloud-dashboard")
                    )
                elif command["kind"] == "fix":
                    result["result"] = public_repair(
                        Repairs(config, self.store).enqueue(command["target"], "cloud-dashboard")
                    )
                elif command["kind"] == "review":
                    result["result"] = PullRequests(config, self.store).enqueue(
                        command["target"], command["payload"]["number"]
                    )
                elif command["kind"] == "scan":
                    scans = RepositoryScans(PullRequests(config, self.store))
                    result["result"] = relay_scan(scans.enqueue(command["target"]))
                elif command["kind"] == "studio":
                    from .studio import Studio

                    action = command["payload"]
                    result["result"] = Studio(config, self.store).dispatch(
                        action["action"], action["payload"], identity
                    )
                    if len(encoded(result["result"])) > 60000:
                        result["result"] = None
                        raise ValueError("The agent result exceeded the cloud page size. Use a smaller page.")
                else:
                    enabled = command["payload"]["enabled"]
                    targets = set_selection(config, command["kind"], command["target"], enabled)
                    result["result"] = {"enabled": enabled, "targets": targets}
                if command["kind"] in {"fix", "review"}:
                    # Keep findings in the refreshed snapshot and permanent command receipts small.
                    result["result"].pop("reviews", None)
                result["error"] = None
            except Exception as error:
                result["result"] = None
                if command["kind"] == "fix" and isinstance(error, ValueError) and str(error) in REPAIR_ERRORS:
                    result["error"] = REPAIR_ERRORS[str(error)]
                elif isinstance(error, ValueError) and str(error) in ACTION_ERRORS:
                    result["error"] = str(error)
                else:
                    result["error"] = (
                        "Command could not be completed locally. Review local configuration and state."
                    )
        self.save_result(result, discard_after)
        return True, result["error"] is None and discard_after is None

    def _valid_expiry(self, expiry) -> bool:
        if type(expiry) not in {int, float} or not math.isfinite(expiry):
            return False
        now = self.clock()
        if not now < expiry <= now + COMMAND_LIFETIME + COMMAND_CLOCK_SKEW:
            return False
        # The relay leases commands by expiry, without a trustworthy client timestamp.
        # Reject anything that could have been queued before access was restored.
        return self.exposure is None or (self.exposure is not True and expiry > self.exposure)

    def valid_command(self, command: dict) -> bool:
        if set(command) != {"id", "kind", "target", "payload", "expires_at"}:
            return False
        if not self._valid_expiry(command["expires_at"]):
            return False
        target, payload, kind = command["target"], command["payload"], command["kind"]
        if not isinstance(target, str) or not 1 <= len(target) <= 200 or not isinstance(payload, dict):
            return False
        if kind == "fix":
            return not payload and bool(
                re.fullmatch(r"OW-[0-9]{1,17}", target) or REVIEW_REF.fullmatch(target)
            )
        if kind == "review":
            return valid_review_command(target, payload)
        if kind == "scan":
            return valid_scan_command(target, payload)
        if kind == "studio":
            return _valid_studio_command(target, payload)
        return (
            kind in ("services", "projects")
            and set(payload) == {"enabled"}
            and type(payload["enabled"]) is bool
        )

    async def collect_icons(self):
        """Use the existing daily cache without delaying command polling."""
        try:
            enabled = [target.id for target in self.config.targets if target.enabled][:100]
            # Preserve Favicons' daily origin cache across selection/config refreshes.
            updated = Favicons(
                self.config.model_copy(
                    update={
                        "targets": [t for t in self.config.targets if t.enabled],
                    }
                )
            )
            self.favicons.origins = updated.origins
            for target in enabled:
                if self.stop.is_set():
                    break
                icon = await asyncio.wait_for(self.favicons.get(target), timeout=15)
                if icon and len(icon.data) <= 262144:
                    digest = hashlib.sha256(icon.data).hexdigest()
                    if self.icon_hashes.get(target) != digest:
                        self.icons[target] = {
                            "target": target,
                            "content_type": icon.content_type,
                            "data_base64": base64.b64encode(icon.data).decode("ascii"),
                        }
                        self.icon_hashes[target] = digest
        except (Exception, asyncio.CancelledError):
            pass

    async def _anonymous_response(self, requested: str, *, as_json: bool) -> tuple[int, str]:
        # Always use separate clients. Neither bridge credentials nor a cookie set by
        # one path may influence the other result. Never follow or read the response.
        async with (
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=5, transport=self.anonymous_transport
            ) as client,
            client.stream("GET", requested, headers=relay_probe_headers(as_json)) as response,
        ):
            return response.status_code, response.headers.get("location", "")

    async def _anonymous_check(self, path):
        requested = self.origin + path
        try:
            # One deadline covers both requests, including a possible SSO challenge.
            async with asyncio.timeout(ACCESS_TIMEOUT):
                status, location = await self._anonymous_response(requested, as_json=False)
                if vercel_sso_challenge(requested, status, location):
                    status, location = await self._anonymous_response(requested, as_json=True)
                return relay_access_problem(status, location)
        except (httpx.HTTPError, httpx.InvalidURL, OSError):
            return "relay_unverified"

    async def _access_error(self):
        checked = self.access_checked
        if checked is not None and 0 <= self.clock() - checked < ACCESS_CHECK_SECONDS:
            return None
        self.access_checked = None
        # A timeout on either route must not mask confirmed exposure on the other.
        results = await asyncio.gather(self._anonymous_check("/"), self._anonymous_check("/api/snapshot"))
        for problem in RELAY_ACCESS_PROBLEMS:
            if problem in results:
                if problem == "relay_access":
                    self.exposure = True
                    await retry_write(self.store.set, "cloud_bridge_exposure", True, max_attempts=6)
                return problem
        if self.exposure is True:
            cutoff = self.clock() + COMMAND_LIFETIME + COMMAND_CLOCK_SKEW
            await retry_write(self.store.set, "cloud_bridge_exposure", cutoff, max_attempts=6)
            self.exposure = cutoff
            self.next_snapshot = 0
        self.access_checked = self.clock()
        return None

    async def exchange(self, payload: dict) -> dict:
        async def request(client):
            async with client.stream(
                "POST",
                self.url,
                content=gzip.compress(encoded(payload)),
                headers=self.headers,
                timeout=20,
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                data = bytearray()
                async for part in response.aiter_bytes():
                    data.extend(part)
                    if len(data) > 262144:
                        raise ValueError("Relay response exceeded its limit")
                result = json.loads(data)
                if not isinstance(result, dict) or not isinstance(result.get("acknowledged"), list):
                    raise ValueError("Invalid relay response")
                self.share_checks = response.headers.get("X-OpsWatch-Project-Checks") == "from-services"
                return result

        if self.client:
            return await request(self.client)
        async with httpx.AsyncClient(trust_env=False) as client:
            return await request(client)

    def _record_sync(self, code):
        now = self.clock()
        error = {"at": now, "code": code} if code else None
        with self.store.db as db:
            db.executemany(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                [
                    ("cloud_bridge_heartbeat", json.dumps(now)),
                    ("cloud_bridge_last_error", json.dumps(error)),
                ],
            )

    async def sync_once(self) -> bool:
        code = None
        try:
            # Only publication may use the last valid settings during a partial
            # edit. Every command reloads the file strictly before execution.
            self.current_config(display_only=True)
            if code := await self._access_error():
                log.warning(SYNC_PAUSED, RELAY_ACCESS_PROBLEMS[code])
                return False
            payload = {}
            if self.clock() >= self.next_snapshot:
                if (current := relay_snapshot(self.config, share_checks=self.share_checks)) is not None:
                    payload["snapshot"] = current
                else:
                    code = "snapshot_too_large"
            if (
                self.publish_icons
                and self.clock() >= self.next_icons
                and (self.icon_task is None or self.icon_task.done())
            ):
                self.icon_task = asyncio.create_task(self.collect_icons())
                self.next_icons = self.clock() + 3600
            for batch_index in range(8):
                pending = self.pending_results()
                if pending:
                    payload["results"] = pending
                enabled = {t.id for t in self.config.targets if t.enabled}
                icons = []
                for key, icon in self.icons.items():
                    if key not in enabled:
                        continue
                    candidate = icons + [icon]
                    if len(encoded({**payload, "icons": candidate})) > REQUEST_LIMIT:
                        break
                    icons = candidate
                    if len(icons) == 8:
                        break
                if icons:
                    payload["icons"] = icons
                previous_support = self.share_checks
                # A batch of commands may outlive the original access check.
                if access_error := await self._access_error():
                    code = access_error
                    log.warning(SYNC_PAUSED, RELAY_ACCESS_PROBLEMS[code])
                    return False
                response = await self.exchange(payload)
                # The denial may have expired while we were waiting for the relay.
                if response.get("command") and (access_error := await self._access_error()):
                    code = access_error
                    log.warning(SYNC_PAUSED, RELAY_ACCESS_PROBLEMS[code])
                    return False
                sent_ids = {result["id"] for result in pending}
                with self.store.db:
                    for identity in response["acknowledged"]:
                        if command_id(identity) in sent_ids:
                            self.store.db.execute(
                                "UPDATE cloud_bridge_commands SET acknowledged=1 WHERE id=?", (identity,)
                            )
                if "snapshot" in payload:
                    self.next_snapshot = self.clock() + 30
                if previous_support and not self.share_checks:
                    # A rollback needs a complete snapshot on the next poll.
                    self.next_snapshot = 0
                for icon in icons:
                    if self.icons.get(icon["target"]) == icon:
                        del self.icons[icon["target"]]
                received, mutated = self.process_command(response.get("command"))
                if not received:
                    return True
                self.active_until = self.clock() + 30
                # Keep the update due until the relay actually accepts it,
                # including a mutation in the final slot of a full batch.
                if mutated:
                    self.next_snapshot = 0
                current = (
                    relay_snapshot(self.config, share_checks=self.share_checks)
                    if mutated and batch_index < 7
                    else None
                )
                if mutated and batch_index < 7 and current is None:
                    code = "snapshot_too_large"
                payload = {"snapshot": current} if current is not None else {}
            return True
        except Exception as error:
            code = (
                f"http_{error.response.status_code}"
                if isinstance(error, httpx.HTTPStatusError)
                else "sync_failed"
            )
            status = f" HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""
            log.warning(
                "Cloud dashboard sync failed (%s%s). Retrying next poll.", type(error).__name__, status
            )
            return False
        finally:
            if not asyncio.current_task().cancelling():
                try:
                    async with asyncio.timeout(5):
                        await retry_write(self._record_sync, code)
                except (sqlite3.Error, TimeoutError):
                    log.warning("Could not save cloud bridge health. Retrying next poll.")

    async def serve(self):
        lock_path = Path(self.config.data_dir) / "cloud-bridge.lock"
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("The cloud bridge is already running") from None
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(signum, self.stop.set)
            from .studio import StudioWorker

            studio_task = asyncio.create_task(StudioWorker(self.config).supervise(self.stop))
            try:
                while not self.stop.is_set():
                    ok = await self.sync_once()
                    interval = 2 if ok and self.clock() < self.active_until else 10
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.stop.wait(), timeout=interval)
            finally:
                self.stop.set()
                studio_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await studio_task
                if self.icon_task:
                    self.icon_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self.icon_task
                for signum in (signal.SIGTERM, signal.SIGINT):
                    loop.remove_signal_handler(signum)
