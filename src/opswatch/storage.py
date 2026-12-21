from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from .config import Config, Target
from .notifications import Notifications, quiet_resolution
from .redact import sanitize
from .types import Observation

QUIET_KINDS = {"application error", "security"}
QUIET_SECONDS = 15 * 60

# The ordering in the partial index must match the lookup used by the
# verification tracker, including jobs that predate the merge timestamp.
MERGED_ORDER = """CASE WHEN json_type(payload,'$.merged_at') IN ('real','integer')
                 AND json_extract(payload,'$.merged_at')>0
                 THEN json_extract(payload,'$.merged_at') ELSE updated END DESC, id DESC"""


def index_merged_repairs(db):
    db.execute(f"""CREATE INDEX IF NOT EXISTS merged_repair_conditions ON repair_jobs(
        json_extract(payload,'$.evidence.target'),json_extract(payload,'$.evidence.key'),
        {MERGED_ORDER},printf('RF-%04d',id)) WHERE status='merged' AND json_valid(payload)""")
    if db.execute("PRAGMA table_info(unverified_merges)").fetchone():
        return
    # Distinguish a new merge from an expired verification. Keep just the IDs
    # awaiting a first assessment. Older workers also write through these triggers.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if db.execute("PRAGMA table_info(unverified_merges)").fetchone():
        return
    db.execute("CREATE TABLE unverified_merges (job_id INTEGER PRIMARY KEY)")
    db.execute("""INSERT INTO unverified_merges
        SELECT id FROM repair_jobs j WHERE status='merged' AND json_valid(payload)
        AND NOT EXISTS (SELECT 1 FROM repair_verifications WHERE repair_id=printf('RF-%04d',j.id))""")
    for name, event, guard in (
        ("created", "INSERT", "NEW.status='merged'"),
        ("changed", "UPDATE OF status,payload", "NEW.status='merged' OR OLD.status='merged'"),
    ):
        db.execute(f"""CREATE TRIGGER merge_{name} AFTER {event} ON repair_jobs
            WHEN {guard}
            BEGIN
                DELETE FROM unverified_merges WHERE job_id=NEW.id;
                INSERT INTO unverified_merges SELECT NEW.id
                WHERE NEW.status='merged' AND json_valid(NEW.payload)
                AND NOT EXISTS (SELECT 1 FROM repair_verifications
                                WHERE repair_id=printf('RF-%04d',NEW.id));
            END""")
    db.execute("""CREATE TRIGGER merge_removed AFTER DELETE ON repair_jobs
        BEGIN DELETE FROM unverified_merges WHERE job_id=OLD.id; END""")
    db.execute("""CREATE TRIGGER merge_assessed AFTER INSERT ON repair_verifications
        BEGIN DELETE FROM unverified_merges WHERE job_id=CAST(substr(NEW.repair_id,4) AS INTEGER)
              AND printf('RF-%04d',job_id)=NEW.repair_id; END""")


async def retry_write(operation, /, *args, max_attempts=None, threaded=False, **kwargs):
    """Retry only rolled-back SQLite transactions. Offload only operations opening their own connection."""
    delay = 0.05
    attempts = 0
    while True:
        attempts += 1
        try:
            if threaded:
                return await asyncio.to_thread(operation, *args, **kwargs)
            return operation(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            if asyncio.current_task().cancelling():
                # The next worker recovers jobs that could not be settled at shutdown.
                raise asyncio.CancelledError from None
            if max_attempts is not None and attempts >= max_attempts:
                raise
        await asyncio.sleep(delay)
        delay = min(delay * 2, 1)


async def write_row(db, sql, parameters):
    def update():
        with db:
            return db.execute(sql, parameters).rowcount

    return await retry_write(update)


class Store:
    def __init__(self, data_dir: str, *, timeout: float = 10):
        self.verification_candidates: tuple[tuple, tuple[int, ...]] | None = None
        directory = Path(data_dir)
        self.directory = directory.resolve()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        self.db = sqlite3.connect(directory / "opswatch.sqlite3", timeout=timeout)
        try:
            self._initialize(directory)
        except BaseException:
            self.db.close()
            raise

    def _initialize(self, directory: Path):
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS state (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checks (
                target TEXT, key TEXT, kind TEXT, healthy INTEGER,
                failures INTEGER DEFAULT 0, successes INTEGER DEFAULT 0,
                title TEXT, evidence TEXT, checked REAL,
                PRIMARY KEY(target, key)
            );
            CREATE TABLE IF NOT EXISTS repair_verifications (
                repair_id TEXT PRIMARY KEY,
                incident_ref TEXT NOT NULL,
                target TEXT NOT NULL,
                environment TEXT NOT NULL,
                condition_key TEXT NOT NULL,
                incident_kind TEXT NOT NULL,
                status TEXT NOT NULL,
                updated REAL NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS repair_verifications_condition
                ON repair_verifications(target, condition_key, updated DESC);
            CREATE INDEX IF NOT EXISTS verification_environments
                ON repair_verifications(target, condition_key, environment);
            CREATE TABLE IF NOT EXISTS known_working_revisions (
                id INTEGER PRIMARY KEY,
                target TEXT NOT NULL,
                environment TEXT NOT NULL,
                deployment_id TEXT NOT NULL,
                commit_sha TEXT,
                repository TEXT,
                source TEXT NOT NULL,
                repair_ref TEXT,
                incident_ref TEXT,
                observed_at REAL NOT NULL,
                UNIQUE(target, environment, deployment_id)
            );
            CREATE INDEX IF NOT EXISTS known_working_lookup
                ON known_working_revisions(target, environment, observed_at DESC, id DESC);
            CREATE TABLE IF NOT EXISTS query_history (
                bucket INTEGER, target TEXT, key TEXT, calls INTEGER, total_ms REAL,
                PRIMARY KEY(bucket, target, key)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY, target TEXT, key TEXT, kind TEXT,
                severity TEXT, title TEXT, evidence TEXT, action TEXT, next_step TEXT,
                status TEXT, opened REAL, updated REAL, notified REAL, occurrences INTEGER DEFAULT 1
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_incident
                ON incidents(target, key) WHERE status = 'open';
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, payload TEXT, created REAL,
                attempts INTEGER DEFAULT 0, retry_at REAL DEFAULT 0, last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, target TEXT, seen REAL, ip TEXT, path TEXT,
                status INTEGER, trusted INTEGER
            );
            CREATE INDEX IF NOT EXISTS events_window ON events(target, ip, seen);
            CREATE TABLE IF NOT EXISTS pending_security_alerts (
                event_id TEXT PRIMARY KEY, target TEXT NOT NULL, created REAL NOT NULL,
                ip TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocks (
                target TEXT, ip TEXT, expires REAL, state TEXT, detail TEXT,
                PRIMARY KEY(target, ip)
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY, created REAL, target TEXT, action TEXT, detail TEXT
            );
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY, created REAL, backend TEXT, model TEXT, response TEXT
            );
        """)
        os.chmod(directory / "opswatch.sqlite3", 0o600)
        # On upgrade, monitoring may be the first (or only) worker started.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(repair_jobs)")}
        if {"payload", "status", "updated", "id"} <= columns:
            with self.db:
                index_merged_repairs(self.db)
        self._initialize_incident_sequence()

    def _initialize_incident_sequence(self):
        # Older databases used bare SQLite rowids. References can outlive the
        # incident itself in the outbox, delivery state, repairs and Studio.
        if self.get("last_incident_id") is not None:
            return
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            queries = [
                "SELECT max(id) FROM incidents",
                "SELECT max(CAST(json_extract(payload,'$.id') AS INTEGER)) FROM outbox "
                "WHERE json_valid(payload)",
                "SELECT max(CAST(substr(name,17) AS INTEGER)) FROM state WHERE name LIKE 'notification:OW-%'",
            ]
            if "repair_jobs" in tables:
                queries.append("SELECT max(CAST(substr(incident,4) AS INTEGER)) FROM repair_jobs")
            for table in ("studio_jobs", "studio_sessions"):
                if table in tables:
                    queries.append(
                        "SELECT max(CAST(substr(json_extract(document,'$.incident_ref'),4) AS INTEGER)) "
                        f"FROM {table} WHERE json_valid(document)"
                    )
            highest = max(db.execute(query).fetchone()[0] or 0 for query in queries)
            db.execute("INSERT OR IGNORE INTO state VALUES ('last_incident_id', ?)", (str(highest),))

    def _next_incident_id(self) -> int:
        # observe() already holds the write lock for this check. Keep both
        # writes in its transaction, including on upgrades with older writers.
        highest = self.db.execute("SELECT max(id) FROM incidents").fetchone()[0] or 0
        number = max(self.get("last_incident_id", 0), highest) + 1
        self.db.execute("INSERT OR REPLACE INTO state VALUES ('last_incident_id', ?)", (str(number),))
        return number

    def close(self):
        self.db.close()

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM state WHERE name=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value: Any):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))

    @staticmethod
    def incident_dict(row) -> dict:
        result = dict(row)
        result["evidence"] = json.loads(result["evidence"])
        result["ref"] = f"OW-{result['id']:04d}"
        return result

    def incident(self, ref: str) -> dict | None:
        try:
            number = int(ref.upper().removeprefix("OW-"))
        except ValueError:
            return None
        row = self.db.execute("SELECT * FROM incidents WHERE id=?", (number,)).fetchone()
        return self.incident_dict(row) if row else None

    def incidents(self, limit: int = 20, status: str | None = "open") -> list[dict]:
        if status:
            rows = self.db.execute(
                "SELECT * FROM incidents WHERE status=? ORDER BY updated DESC LIMIT ?", (status, limit)
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM incidents ORDER BY updated DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self.incident_dict(row) for row in rows]

    def quiet_candidates(self, target: str, before: float) -> list[sqlite3.Row]:
        # The history page limit must not hide older open conditions. Materialize the
        # keys before observe() updates the same table.
        return self.db.execute(
            """SELECT id,key,kind,updated,occurrences,json_extract(evidence,'$.source') AS source
            FROM incidents WHERE target=? AND status='open'
            AND kind IN ('application error','security') AND updated<?""",
            (target, before),
        ).fetchall()

    def interrupt_quiet(self, target: str):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # Discard continuity, but fence out every poll already in flight.
            through = max(
                time.time(),
                self.get(f"pg_latest_start:{target}", 0),
                self.get(f"pg_started:{target}", 0),
                self.get(f"pg_window:{target}", {}).get("through", 0),
            )
            self._interrupt_quiet(target, through)

    def _interrupt_quiet(self, target: str, through: float, *, clock: int | None = None):
        self.db.execute(
            """UPDATE checks SET successes=0 WHERE target=? AND successes>0
            AND key IN (SELECT key FROM incidents WHERE target=? AND status='open'
            AND kind IN ('application error','security','query performance'))""",
            (target, target),
        )
        self.db.execute(
            "DELETE FROM state WHERE name IN (?,?,?,?)",
            (f"pg_started:{target}", f"pg_sample:{target}", f"pg:{target}", f"pg_reset:{target}"),
        )
        self.db.execute(
            "INSERT OR REPLACE INTO state VALUES (?,?)",
            (
                f"pg_window:{target}",
                json.dumps({"through": through} if clock is None else {"through": through, "clock": clock}),
            ),
        )

    def begin_query_poll(self, target: str) -> tuple[float, int]:
        """Detect clock rollback before I/O, never from a delayed response."""
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            clock_key = f"pg_clock:{target}"
            latest_start = f"pg_latest_start:{target}"
            clock = self.get(clock_key, 0)
            previous_start = self.get(latest_start, 0)
            rollback = now < max(
                previous_start,
                self.get(f"pg_started:{target}", 0),
                self.get(f"pg_sample:{target}", 0),
                self.get(f"pg_window:{target}", {}).get("through", 0),
            )
            if rollback:
                self._interrupt_quiet(target, 0)
            # (start time, clock) identifies a registration even on coarse clocks.
            # A tie supersedes the outstanding request without resetting recovery.
            if rollback or now == previous_start:
                clock += 1
                db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (clock_key, json.dumps(clock)))
            # Record starts separately from accepted samples so a rollback
            # during I/O invalidates the outstanding poll even if it fails.
            db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (latest_start, json.dumps(now)))
            return now, clock

    def invalidate_query_clock(self, target: str, clock: int, sampled_at: float):
        """Retire in-flight polls from the old clock before another sample can use their counters."""
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            if clock != self.get(f"pg_clock:{target}", 0):
                return
            self._interrupt_quiet(target, 0)
            db.executemany(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                [
                    (f"pg_clock:{target}", json.dumps(clock + 1)),
                    (f"pg_latest_start:{target}", json.dumps(sampled_at)),
                ],
            )

    def query_baseline(self, target: str):
        # One SQLite snapshot keeps counters, sample time and poll generation together.
        counters, sampled, generation = f"pg:{target}", f"pg_sample:{target}", f"pg_started:{target}"
        reset = f"pg_reset:{target}"
        state = dict(
            self.db.execute(
                "SELECT name,value FROM state WHERE name IN (?,?,?,?)", (counters, sampled, generation, reset)
            )
        )
        if generation not in state:
            # Counters from before poll tracking have no verifiable continuity.
            return {}, 0, 0, None
        return (
            json.loads(state.get(counters, "{}")),
            json.loads(state.get(sampled, "0")),
            json.loads(state[generation]),
            json.loads(state.get(reset, "null")),
        )

    def save_query_baseline(
        self,
        target: str,
        counters: dict,
        sampled_at: float,
        started: float,
        low_volume: tuple[Observation, ...] | list[Observation] = (),
        *,
        generation: float = 0,
        reset: str | None = None,
        clock: int = 0,
    ) -> bool | None:
        """True accepts deltas, False discards them, None requests recalculation."""
        if sampled_at < started:
            self.invalidate_query_clock(target, clock, sampled_at)
            return False
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            if clock != self.get(f"pg_clock:{target}", 0):
                return False
            previous_start = self.get(f"pg_started:{target}", 0)
            # A newer registration can finish a tied poll whose window is still open.
            saved_clock = self.get(f"pg_saved_clock:{target}", 0)
            if (started, clock) <= (previous_start, saved_clock):
                return False
            if started <= self.get(f"pg_window:{target}", {}).get("through", 0):
                return False
            # A concurrent successful poll advanced the counters. Leave them
            # intact until the collector computes only the remaining interval.
            if previous_start and generation != previous_start:
                return None
            db.execute(
                "INSERT OR REPLACE INTO state VALUES (?,?)", (f"pg_started:{target}", json.dumps(started))
            )
            db.executemany(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                [
                    (f"pg:{target}", json.dumps(counters)),
                    (f"pg_sample:{target}", json.dumps(sampled_at)),
                    (f"pg_reset:{target}", json.dumps(reset)),
                    (f"pg_saved_clock:{target}", json.dumps(clock)),
                ],
            )

            # An interrupted poll cleared the baseline. Keep the fresh counters
            # without publishing deltas that span the interruption.
            if generation != previous_start:
                return False

            # Below the alert threshold, keep measuring without advancing recovery
            # or replacing the last qualifying sample of a still-open incident.
            for item in low_volume:
                if db.execute(
                    "SELECT 1 FROM incidents WHERE target=? AND key=? AND status='open'", (target, item.key)
                ).fetchone():
                    self._record_query_history(item, sampled_at)
                else:
                    self._save_check(item, json.dumps(sanitize(item.evidence)), sampled_at)
        return True

    def _record_query_history(self, item: Observation, now: float):
        calls = item.evidence.get("interval_calls")
        total = item.evidence.get("interval_total_ms")
        if not isinstance(calls, int) or calls <= 0 or not isinstance(total, (int, float)):
            return
        bucket = int(now) // 900 * 900
        self.db.execute("DELETE FROM query_history WHERE bucket <= ?", (bucket - 86400,))
        self.db.execute(
            """INSERT INTO query_history VALUES (?,?,?,?,?)
            ON CONFLICT(bucket,target,key) DO UPDATE SET
            calls=calls+excluded.calls, total_ms=total_ms+excluded.total_ms""",
            (bucket, item.target, item.key, calls, total),
        )

    def observe_query_poll(
        self, target: Target, items: list[Observation], config: Config, started: float, *, clock: int = 0
    ):
        """Only uninterrupted, comparable polls can quiet an unmeasured query."""
        checks = {item.key: item for item in items if item.target == target.id}
        required = ("collector", "database", "query-statistics")
        name = f"pg_window:{target.id}"
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            window = self.get(name, {})
            last = window.get("through", 0)
            # The collector may already have saved a newer sample before its window advances.
            saved_start = self.get(f"pg_started:{target.id}", 0)
            if last > started or saved_start > started:
                return
            healthy = all(key in checks and checks[key].healthy is True for key in required)
            epoch = healthy and checks["query-statistics"].evidence.get("stats_reset")
            if not epoch:
                newer = started > last or clock > window.get("clock", 0)
                if newer and clock == self.get(f"pg_clock:{target.id}", 0):
                    self._interrupt_quiet(target.id, started, clock=clock)
                return
            if last == started:
                return
            # The accepted sample owns this window, even if another registration
            # at the same time could not establish a replacement baseline.
            if saved_start != started or clock != self.get(f"pg_saved_clock:{target.id}", 0):
                return
            continuous = window.get("epoch") == epoch and started - last <= target.interval_seconds * 2 + 30
            current = self.get(f"pg:{target.id}", {})
            rows = db.execute(
                """SELECT i.*,c.key AS query_key,c.checked,c.evidence AS measurement FROM checks c
                LEFT JOIN incidents i ON i.key=c.key AND i.target=c.target AND i.status='open'
                WHERE c.target=? AND c.kind='query performance' AND c.key LIKE 'query:%'
                AND (i.updated<=? OR (i.id IS NULL AND c.healthy IS NOT NULL)) AND c.checked<=?""",
                (target.id, started, started),
            ).fetchall()
            for row in rows:
                key = row["query_key"]
                if key in checks:
                    continue
                # The top-200 sample can omit a still-slow query. Preserve the last measurement
                # and its time. Absence never contributes to a measured recovery streak.
                sample = json.loads(row["measurement"])
                counters = current.get(key[6:])
                comparable = continuous and not (counters and counters.get("baseline_reset"))
                since = sample.get("no_sample_since", max(last, row["checked"])) if comparable else started
                polls = sample.get("no_sample_polls", 0) + 1 if comparable else 1
                quiet_now = (
                    row["id"] is not None
                    and started - since >= QUIET_SECONDS
                    and polls >= max(2, config.recoveries_before_alert)
                )
                sample.update(
                    sample_status="no_recent_sample",
                    no_sample_since=since,
                    no_sample_polls=polls,
                    sample_reason="insufficient_interval" if counters else "outside_sample",
                )
                # Expire previously fast samples too, without implying a new alert
                # or reclassifying a measured recovery as a quiet resolution.
                if row["id"] is not None:
                    sample["quiet"] = quiet_now
                db.execute(
                    """UPDATE checks SET healthy=NULL,failures=0,successes=0,title='No recent sample',
                    evidence=? WHERE target=? AND key=?""",
                    (json.dumps(sample), target.id, key),
                )
                if not quiet_now:
                    continue
                quiet = Observation(
                    target.id,
                    row["key"],
                    row["kind"],
                    None,
                    "No recent sample",
                    {
                        "sample_status": "no_recent_sample",
                        "sample_reason": sample["sample_reason"],
                        "last_sample_at": row["checked"],
                        "last_slow_at": row["updated"],
                        "quiet_seconds": int(started - since),
                        "polls": polls,
                    },
                )
                now = time.time()
                result = self._record_recovery(quiet, row, json.dumps(quiet.evidence), now, True)
                self._finish_sample(quiet, config, result, now)
            db.execute(
                "INSERT OR REPLACE INTO state VALUES (?,?)",
                (name, json.dumps({"epoch": epoch, "through": started, "clock": clock})),
            )

    def checks(self) -> list[dict]:
        result = []
        for row in self.db.execute("SELECT * FROM checks ORDER BY target,key"):
            item = dict(row)
            item["evidence"] = json.loads(item["evidence"])
            result.append(item)
        return result

    def observe(
        self,
        item: Observation,
        config: Config,
        now: float | None = None,
        *,
        quiet_candidate: sqlite3.Row | None = None,
        include_escalation: bool = False,
    ) -> dict | None:
        now = time.time() if now is None else now
        item.title = sanitize(item.title)
        item.action = sanitize(item.action)
        item.next_step = sanitize(item.next_step)
        with self.db:
            # One-shot checks, ingestion and the monitor can write concurrently.
            # Lock before reading the dedup marker, incident and success streak.
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            if item.security_event_id:
                # Consume the detection and save the incident and notification
                # atomically. A rollback leaves the detection ready for recovery.
                claimed = self.db.execute(
                    "DELETE FROM pending_security_alerts WHERE event_id=? AND target=?",
                    (item.security_event_id, item.target),
                )
                if not claimed.rowcount:
                    return None
            if item.dedup_key and self.get(item.dedup_key):
                return None
            row = self.db.execute(
                "SELECT * FROM incidents WHERE target=? AND key=? AND status='open'", (item.target, item.key)
            ).fetchone()
            if quiet_candidate is not None and not _unchanged(row, quiet_candidate):
                return None
            evidence = _event_evidence(item, row)
            notification = self._apply_sample(item, config, row, evidence, now)
            result = self._finish_sample(item, config, notification, now)
            if (
                notification
                and item.healthy is False
                and notification["severity"] == "critical"
                and (not row or row["severity"] != "critical")
            ):
                # A queued warning can already cover the Telegram alert. Diagnosis
                # still sees the first escalation, without queuing another message.
                first = self.db.execute(
                    "INSERT OR IGNORE INTO state VALUES (?,?)",
                    ("first_critical:" + notification["ref"], json.dumps(now)),
                ).rowcount
                if first and row and include_escalation:
                    return {**notification, "first_escalation": True}
            return result

    def _save_check(self, item: Observation, evidence: str, now: float) -> tuple[int, int]:
        previous = self.db.execute(
            "SELECT * FROM checks WHERE target=? AND key=?", (item.target, item.key)
        ).fetchone()
        failures = ((previous["failures"] if previous else 0) + 1) if item.healthy is False else 0
        successes = ((previous["successes"] if previous else 0) + 1) if item.healthy is True else 0
        self.db.execute(
            """INSERT OR REPLACE INTO checks
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                item.target,
                item.key,
                item.kind,
                item.healthy,
                failures,
                successes,
                item.title,
                evidence,
                now,
            ),
        )
        if item.kind == "query performance":
            self._record_query_history(item, now)
        return failures, successes

    def _apply_sample(self, item, config, row, evidence, now):
        failures, successes = self._save_check(item, evidence, now)
        if item.healthy is False:
            required = 1 if item.immediate else config.failures_before_alert
            if failures >= required:
                if row:
                    number = row["id"]
                    due = self._repeat_failure(item, config, row, evidence, now)
                else:
                    cursor = self.db.execute(
                        """INSERT INTO incidents
                        (id,target,key,kind,severity,title,evidence,action,next_step,status,
                         opened,updated,notified)
                        VALUES (?,?,?,?,?,?,?,?,?,'open',?,?,?)""",
                        (
                            self._next_incident_id(),
                            item.target,
                            item.key,
                            item.kind,
                            item.severity,
                            item.title,
                            evidence,
                            item.action,
                            item.next_step,
                            now,
                            now,
                            now,
                        ),
                    )
                    number, due = cursor.lastrowid, True
                return self._failure_notification(number, row, due, config)
        if item.healthy is True and row:
            return self._record_recovery(
                item, row, evidence, now, successes >= config.recoveries_before_alert
            )
        return None

    def _failure_notification(self, number, row, due, config):
        if not due and config.telegram.notifications != "important":
            return None
        notification = self.incident(str(number))
        notification["event"] = "reminder" if row else "opened"
        return notification

    def _repeat_failure(self, item, config, row, evidence, now) -> bool:
        escalate = item.severity == "critical" and row["severity"] != "critical"
        due = escalate or now - row["notified"] >= config.reminder_seconds
        self.db.execute(
            """UPDATE incidents SET updated=?, occurrences=occurrences+1,
            title=?, severity=?, evidence=?, action=?, next_step=?, notified=? WHERE id=?""",
            (
                now,
                item.title,
                item.severity,
                evidence,
                item.action,
                item.next_step,
                now if due else row["notified"],
                row["id"],
            ),
        )
        return due

    def _record_recovery(self, item, row, evidence, now, confirmed):
        if not confirmed:
            if row["kind"] in QUIET_KINDS:
                # A partial quiet streak is still an open failure.
                self.db.execute(
                    """UPDATE checks SET healthy=0,title=?,evidence=?,checked=? WHERE target=? AND key=?""",
                    (row["title"], row["evidence"], row["updated"], item.target, item.key),
                )
            return None
        # Preserve the sanitized failure and keep the new observation separate.
        failure = json.loads(row["evidence"])
        failure["recovery"] = json.loads(evidence)
        resolution = json.dumps(failure)
        self.db.execute(
            "UPDATE incidents SET status='resolved',updated=?,evidence=? WHERE id=?",
            (now, resolution, row["id"]),
        )
        if row["kind"] in QUIET_KINDS:
            # Quiet polls have no replacement health sample.
            self.db.execute(
                "UPDATE checks SET evidence=? WHERE target=? AND key=?",
                (resolution, item.target, item.key),
            )
        notification = self.incident(str(row["id"]))
        notification["event"] = "resolved"
        return notification

    def _finish_sample(self, item, config, notification, now):
        if notification:
            if Notifications(config, self).eligible(notification, now, check_pending=True):
                self.db.execute(
                    "INSERT INTO outbox(payload,created) VALUES (?,?)", (json.dumps(notification), now)
                )
            else:
                notification = None
        if item.dedup_key:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (item.dedup_key, json.dumps(now)))
        for key, value in item.checkpoint.items():
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))
        return notification

    def pending(self) -> list[dict]:
        return [
            dict(row)
            for row in self.db.execute(
                """SELECT p.* FROM outbox p WHERE p.retry_at<=? AND NOT EXISTS (
                    SELECT 1 FROM outbox e WHERE e.id<p.id
                    AND json_extract(e.payload,'$.id')=json_extract(p.payload,'$.id')
                ) ORDER BY p.id LIMIT 20""",
                (time.time(),),
            )
        ]

    def delivered(self, number: int, notification: dict | None = None):
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE id=?", (number,))
            if notification:
                self.db.execute(
                    "INSERT OR REPLACE INTO state VALUES (?,?)",
                    (
                        "notification:" + notification["ref"],
                        json.dumps(
                            {
                                "sent_at": time.time(),
                                "severity": notification["severity"],
                                "recovered": notification.get("status") == "resolved"
                                and not quiet_resolution(notification),
                            }
                        ),
                    ),
                )

    def retry(self, number: int, error: str, delay: float = 0):
        with self.db:
            row = self.db.execute("SELECT attempts FROM outbox WHERE id=?", (number,)).fetchone()
            if row:
                self.db.execute(
                    "UPDATE outbox SET attempts=attempts+1,retry_at=?,last_error=? WHERE id=?",
                    (time.time() + max(delay, min(900, 2 ** min(row[0] + 3, 10))), sanitize(error), number),
                )

    def audit(self, target: str, action: str, detail: dict):
        with self.db:
            self.db.execute(
                "INSERT INTO audit(created,target,action,detail) VALUES (?,?,?,?)",
                (time.time(), target, action, json.dumps(sanitize(detail))),
            )

    def _prune_links(self, cutoff):
        for prefix, table in (("PR", "pr_reviews"), ("RF", "repair_jobs"), ("FX", "review_fixes")):
            pattern = f"nightly_threads:{prefix}-*"
            columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
            if not {"id", "updated"} <= columns:
                self.db.execute("DELETE FROM state WHERE name GLOB ?", (pattern,))
                continue
            self.db.execute(
                f"""DELETE FROM state WHERE name GLOB ? AND NOT EXISTS (
                    SELECT 1 FROM {table} WHERE id=CAST(substr(state.name, ?) AS INTEGER)
                    AND updated>=?)""",
                (pattern, len(pattern), cutoff),
            )

    def prune(self, retention_days: int, *, targets: list[Target] | None = None):
        from .verification import prune_verifications

        cutoff = time.time() - retention_days * 86400
        with self.db:
            if self.db.execute("PRAGMA table_info(finding_feedback)").fetchone():
                self.db.execute("DELETE FROM finding_feedback WHERE updated<?", (cutoff,))
            self.db.execute("DELETE FROM events WHERE seen<?", (cutoff,))
            self.db.execute("DELETE FROM pending_security_alerts WHERE created<?", (cutoff,))
            self.db.execute(
                """DELETE FROM checks WHERE checked<? AND healthy=1
                AND kind IN ('application error','security')
                AND json_extract(evidence,'$.recovery.quiet_seconds') IS NOT NULL""",
                (cutoff,),
            )
            self.db.execute(
                """DELETE FROM checks WHERE checked<? AND kind='query performance'
                AND NOT EXISTS (SELECT 1 FROM incidents i WHERE i.target=checks.target
                AND i.key=checks.key AND (i.status='open' OR i.updated>=?))""",
                (cutoff, cutoff),
            )
            self.db.execute(
                "DELETE FROM state WHERE name IN (SELECT printf('first_critical:OW-%04d',id) "
                "FROM incidents WHERE status='resolved' AND updated<?)",
                (cutoff,),
            )
            self.db.execute("DELETE FROM incidents WHERE status='resolved' AND updated<?", (cutoff,))
            self.db.execute(
                "DELETE FROM state WHERE name GLOB 'notification:OW-*' AND NOT EXISTS "
                "(SELECT 1 FROM incidents WHERE id=CAST(substr(state.name,17) AS INTEGER))"
            )
            self._prune_links(cutoff)
            prune_verifications(self, cutoff, targets)
            self.db.execute("DELETE FROM audit WHERE created<?", (cutoff,))
            self.db.execute("DELETE FROM agent_runs WHERE created<?", (cutoff,))
            self.db.execute(
                "DELETE FROM state WHERE (name LIKE 'logseen:%' OR name LIKE 'sentryseen:%' "
                "OR name LIKE 'buttonseen:%') "
                "AND CAST(value AS REAL)<?",
                (cutoff,),
            )


def _unchanged(row: sqlite3.Row | None, candidate: sqlite3.Row) -> bool:
    if row is None:
        return False
    current, original = dict(row), dict(candidate)
    return (
        all(current[k] == original[k] for k in ("id", "kind", "updated", "occurrences"))
        and json.loads(current["evidence"]).get("source") == original["source"]
    )


def _event_evidence(item: Observation, row: sqlite3.Row | None) -> str:
    evidence = sanitize(item.evidence)
    if row and item.healthy is False and item.kind in QUIET_KINDS:
        source = json.loads(dict(row)["evidence"]).get("source")
        if source != evidence.get("source") and not item.key.startswith("sentry:"):
            # A new sample from one source cannot clear the other source's failure.
            evidence["source"] = "mixed"
    return json.dumps(evidence)
