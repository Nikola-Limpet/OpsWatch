"""Durable GitHub PR reviews with an optional, revision-pinned comment outbox."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import closing, nullcontext
from itertools import batched, islice

import yaml

from .account_reviews import (
    ACCOUNT,
    AUTO_SINCE,
    BEGIN_IMMEDIATE,
    SCAN,
    account_targets,
    read_state,
    withdraw_publication,
)
from .codex_runtime import codex_model
from .config import Config
from .github_pulls import authored_by, github_account, require_signatures
from .nightly_links import ThreadLinks
from .nightly_reviews import NightlyReviews, nightly_review_project, review_runner
from .process import run
from .redact import sanitize
from .repairs import RUNNING, DailyLimitReached, _github_environment, repair_environment
from .repository_scans import scan_snapshot
from .review_fetch import Revision, fetch_diff
from .review_metrics import ReviewMetrics
from .reviewers import review_patch, review_preferences, review_status
from .storage import Store, retry_write, write_row

SCAN_INTERVAL = 120
STATE_LOOKUPS_PER_SCAN = 4
STATE_BATCH_SIZE = 16
MANUAL_WITHDRAWN = "Manual review interrupted because account coverage was turned off."


class _DraftPull(ValueError):
    """An automatic candidate moved back to draft while it was queued."""


def _check_revision(job, info, effective, desktop_viewer):
    if (
        info.get("state") != "OPEN"
        or effective != "open"
        or not info.get("baseRefName")
        or (job["base"] and info["baseRefName"] != job["base"])
        or type(info.get("changedFiles")) is not int
        or info["changedFiles"] < 1
        or any(type(info.get(k)) is not int or info[k] < 0 for k in ("additions", "deletions"))
        or not all(re.fullmatch("[a-f0-9]{40}", str(info.get(k))) for k in ("headRefOid", "baseRefOid"))
    ):
        raise ValueError("Expected an open PR targeting the configured base branch")
    if desktop_viewer:
        if info.get("isCrossRepository") is not False:
            raise ValueError("Nightly reviews require a verified same-repository PR. Forks are unsupported.")
        if not authored_by(info, desktop_viewer[0]):
            raise ValueError(
                "Nightly requires the signed-in account to author the PR and every commit. "
                "Use the read-only Codex reviewer for other contributors."
            )
    if job["auto_since"] is not None and info.get("isDraft") is not False:
        raise _DraftPull("Automatic reviews require a PR ready for review.")
    if job["expected_head"] and info["headRefOid"] != job["expected_head"]:
        raise ValueError("A new push superseded this revision.")


def _repositories(config):
    if not config.repair.enabled:
        return {}
    enabled = {target.repair_repo for target in config.targets if target.enabled}
    return {repo.id: repo for repo in config.repair.repositories if repo.id in enabled}


def saved_review(row):
    """Decode a single job without letting damaged records break the entire queue."""
    try:
        reports = json.loads(row["reviews"])
        progress = (
            json.loads(row["review_progress"])
            if "review_progress" in row.keys() and row["review_progress"]
            else None
        )
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Unreadable review data") from None
    if not isinstance(reports, list) or not all(isinstance(report, dict) for report in reports):
        raise ValueError("Invalid review reports")
    if progress is not None and (
        not isinstance(progress, dict)
        or not {"masked_lines", "omitted_files"} <= progress.keys()
        or any(type(v) is not int or v < 0 for v in progress.values())
    ):
        raise ValueError("Invalid review progress")
    return reports, progress


def _public(row):
    status, error = row["status"], row["error"]
    try:
        reports, progress = saved_review(row)
    except ValueError:
        reports, progress = [], None
        status, error = "blocked", "Saved review data is unreadable. Request a new review."
    lifecycle = dict(row)
    state = lifecycle.get("pull_state", lifecycle.get("pr_state"))
    observed = lifecycle.get("pull_observed_ns", lifecycle.get("pr_observed_ns"))
    return sanitize(
        {
            "id": f"PR-{row['id']:04d}",
            "repository": row["mapped_repository"]
            if "mapped_repository" in row.keys()
            else row["repository"],
            "number": row["number"],
            "pr_state": state,
            "open_observed_at": observed / 1_000_000_000 if observed is not None and state is None else None,
            "comment_status": row["comment_status"] if "comment_status" in row.keys() else None,
            "comment_url": row["comment_url"] if "comment_url" in row.keys() else None,
            "pr_url": f"https://github.com/{row['github']}/pull/{row['number']}",
            "status": status,
            "superseded": "latest_id" in row.keys() and row["id"] != row["latest_id"],
            "automatic": "auto_since" in row.keys() and row["auto_since"] is not None,
            "updated": row["updated"],
            "head_sha": row["head_sha"],
            "reviews": [
                {k: v for k, v in report.items() if k not in {"anchors", "assessments"}} for report in reports
            ],
            "review_progress": progress,
            "coverage_limited": any(r.get("coverage_limited") for r in reports)
            or bool(progress and (progress["masked_lines"] or progress["omitted_files"])),
            "error": error,
        }
    )


def auto_status(config, db):
    since = read_state(db, AUTO_SINCE)
    scan = read_state(db, SCAN) or {}
    scope = read_state(db, ACCOUNT) or {}
    return {
        "enabled": bool(scope or config.repair.enabled) and since is not None,
        "account": scope.get("account"),
        "post_comments": since is not None and scope.get("post_comments", False),
        "enabled_since": since,
        "interval_seconds": SCAN_INTERVAL,
        "max_per_day": config.repair.max_reviews_per_day,
        "last_scan": scan if since is not None and scan.get("since") == since else None,
    }


def _visible_reviews(db, repos, scope, *, pull=None):
    if db is None:
        return [], 0
    columns = {row[1] for row in db.execute("PRAGMA table_info(pr_reviews)")}
    if not columns:
        return [], 0

    # Read older databases without migrating them from the dashboard process.
    delivery = "r.comment_status" if "comment_status" in columns else "NULL"
    # Resolve both fields from one revision, even outside the current mapping.
    lifecycle_join = ""
    state = "r.pr_state" if "pr_state" in columns else "NULL"
    observation = "NULL"
    if {"pr_state", "pr_observed_ns"} <= columns:
        lifecycle_join = """JOIN pr_reviews life ON life.id=(
            SELECT h.id FROM pr_reviews h
            WHERE h.github=r.github COLLATE NOCASE AND h.number=r.number
            ORDER BY (h.pr_state IS 'merged') DESC, h.pr_observed_ns DESC, h.id DESC LIMIT 1)"""
        state, observation = "life.pr_state", "life.pr_observed_ns"
    delivery = f"CASE WHEN {state} IS NULL THEN {delivery} END"
    revision = "coalesce(r.head_sha,r.expected_head)" if "expected_head" in columns else "r.head_sha"
    mapped = [[repo.id, repo.github, repo.base] for repo in repos.values()]
    heads = read_state(db, "review_heads", {}) if scope else {}
    # A fix can outlive the dashboard history window. Rank just its PR with the
    # same force-push and scope rules as the dashboard, before applying any limits.
    restrict = "AND r.github=? COLLATE NOCASE AND r.number=?" if pull else ""
    only_current = "WHERE s.id=s.latest_id" if pull else ""
    # Rank against the observed commit before limiting history. A force push
    # can make an earlier verdict current again without another Codex call.
    rows = db.execute(
        f"""WITH mapped(repository,github,base) AS (
              SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]')
              FROM json_each(?)
            ), visible AS (
              SELECT r.id, r.github, r.number, r.status, coalesce(m.repository,r.github) AS mapped_repository,
                     {state} AS pull_state, {observation} AS pull_observed_ns,
                     {delivery} AS delivery, {revision} AS revision,
                     json_extract(?, '$."' || lower(r.github) || '#' || r.number || '"[0]') AS observed
              FROM pr_reviews r {lifecycle_join} LEFT JOIN mapped m
              ON m.github=r.github COLLATE NOCASE AND (m.base='' OR
                  (m.repository=r.repository AND m.base=r.base))
              WHERE (m.repository IS NOT NULL OR (r.status='interrupted' AND r.error=?)) {restrict}
            ), ranked AS (
              SELECT *, max(id) OVER pr AS newest_id,
                     max(id) FILTER (WHERE observed IS NULL OR revision=observed
                        OR (revision IS NULL AND status!='interrupted')) OVER pr AS latest_id
              FROM visible WINDOW pr AS (PARTITION BY github COLLATE NOCASE, number)
            ), selected AS (
              SELECT * FROM ranked WHERE status IN ('queued','reviewing') OR delivery='pending'
                OR id IN (SELECT id FROM ranked WHERE delivery='failed' ORDER BY id DESC LIMIT 20)
                OR id IN (SELECT id FROM ranked ORDER BY id DESC LIMIT 20)
                OR id IN (SELECT id FROM ranked WHERE id=latest_id AND id!=newest_id
                          AND revision=observed ORDER BY newest_id DESC LIMIT 20)
            )
            SELECT r.*, s.mapped_repository, s.latest_id, s.pull_state, s.pull_observed_ns,
                   (SELECT count(*) FROM visible WHERE delivery='failed') AS failures
            FROM selected s JOIN pr_reviews r ON s.id=r.id {only_current} ORDER BY s.id DESC""",
        (json.dumps(mapped), json.dumps(heads), MANUAL_WITHDRAWN if not scope else None, *(pull or ())),
    ).fetchall()
    return [_public(row) for row in rows], rows[0]["failures"] if rows else 0


def review_history(config, db, *, pull=None):
    scope = read_state(db, ACCOUNT)
    repos = account_targets(scope) if scope else _repositories(config)
    jobs, failures = _visible_reviews(db, repos, scope, pull=pull)
    return repos, jobs, failures


def review_snapshot(config, db):
    repos, jobs, failures = review_history(config, db)
    return {
        "auto_reviews": auto_status(config, db),
        "review_repositories": [{"id": repo.id, "github": repo.github} for repo in repos.values()],
        "review_failed_deliveries": failures,
        "pr_reviews": jobs,
        "repository_scans": scan_snapshot(db, repos),
    }


class PullRequests:
    def __init__(self, config: Config, store: Store):
        self.config, self.store, self.db = config, store, store.db
        self._state_cursor = None
        with self.db:
            self.db.execute(BEGIN_IMMEDIATE)
            self.db.execute("""CREATE TABLE IF NOT EXISTS pr_reviews (
                id INTEGER PRIMARY KEY, repository TEXT NOT NULL, github TEXT NOT NULL,
                base TEXT NOT NULL, number INTEGER NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, head_sha TEXT,
                reviews TEXT NOT NULL DEFAULT '[]', error TEXT, auto_since REAL)""")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(pr_reviews)")}
            additions = {
                "auto_since": "REAL",
                "expected_head": "TEXT",
                "base_sha": "TEXT",
                "started": "REAL",
                "pr_state": "TEXT",
                "pr_observed_ns": "INTEGER",
                "review_progress": "TEXT",
                "metrics": "TEXT",
                "publish": "INTEGER DEFAULT 0",
                "comment_status": "TEXT",
                "comment_url": "TEXT",
                "comment_attempts": "INTEGER DEFAULT 0",
                "comment_retry_at": "REAL DEFAULT 0",
            }
            for name, kind in additions.items():
                if name not in columns:
                    self.db.execute(f"ALTER TABLE pr_reviews ADD COLUMN {name} {kind}")
            if "started" not in columns:
                # Older workers recorded the reviewed head just before launching Codex.
                self.db.execute("UPDATE pr_reviews SET started=updated WHERE head_sha IS NOT NULL")
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pr_reviews_pull ON pr_reviews(github COLLATE NOCASE,number)"
            )
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pr_reviews_lifecycle ON pr_reviews("
                "github COLLATE NOCASE,number,(pr_state IS 'merged') DESC,pr_observed_ns DESC,id DESC)"
            )
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pr_reviews_state "
                "ON pr_reviews(github COLLATE NOCASE,number,pr_state)"
            )

            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pr_refresh_account ON pr_reviews(github COLLATE NOCASE,number) "
                "WHERE pr_state IS NOT 'merged'"
            )
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pr_refresh_service ON pr_reviews("
                "github COLLATE NOCASE,repository,base,number) WHERE pr_state IS NOT 'merged'"
            )

    def _last_observation(self, github, number):
        """Read the PR-wide lifecycle under the caller's write lock."""
        row = self.db.execute(
            "SELECT pr_state,pr_observed_ns FROM pr_reviews WHERE github=? COLLATE NOCASE AND number=? "
            "ORDER BY (pr_state IS 'merged') DESC, pr_observed_ns DESC, id DESC LIMIT 1",
            (github, number),
        ).fetchone()
        return tuple(row) if row else (None, None)

    async def observe_pull(self, github, number, fetch, **guards):
        """Retry stale metadata once before authorizing work on an open PR."""
        expected = f"https://github.com/{github}/pull/{number}"
        for attempt in range(2):
            observed_ns = time.time_ns()
            info = json.loads(await fetch())
            if not isinstance(info, dict) or str(info.get("url")).casefold() != expected.casefold():
                return {}, None
            state = info.get("state")
            effective = await retry_write(self.record_state, github, number, state, observed_ns, **guards)
            if effective != "stale_open":
                return info, effective
            if attempt:
                raise ValueError("Conflicting pull request states. Retry after GitHub refreshes.")

    def record_state(
        self, github, number, state, observed_ns, *, since=None, mapping=None, review_id=None, fix_id=None
    ):
        """Order observations by request start, including unchanged state and older revisions."""
        if state not in ("OPEN", "MERGED", "CLOSED"):
            return
        value = None if state == "OPEN" else state.lower()
        with self.db as db:
            db.execute(BEGIN_IMMEDIATE)
            if since is not None and read_state(db, AUTO_SINCE) != since:
                return
            if mapping is not None and mapping not in self.current_mappings():
                return
            if (
                review_id is not None
                and not db.execute(
                    "SELECT 1 FROM pr_reviews WHERE id=? AND status='reviewing'", (review_id,)
                ).fetchone()
            ):
                return
            if fix_id is not None:
                fix = db.execute("SELECT status FROM review_fixes WHERE id=?", (fix_id,)).fetchone()
                if not fix or fix[0] not in RUNNING or fix[0] == "cancel_requested":
                    return
            return self._record_locked(github, number, value, observed_ns)

    def _record_locked(self, github, number, value, observed_ns):
        """Apply a single observation under the caller's write lock."""
        previous, timestamp = self._last_observation(github, number)
        if previous == "merged":
            # Repair mixed histories written by earlier workers without reopening the PR.
            value, observed_ns = previous, timestamp
        elif value != "merged" and timestamp is not None and timestamp >= observed_ns:
            # A newer OPEN may follow a close and reopen on a different head.
            # Never authorize work with the earlier response's metadata.
            return previous or "stale_open"
        # Seek only the other states, including mixed histories from older workers.
        # The newest row carries the PR clock even when no revision changed state.
        for other in (None, "closed", "merged"):
            if other != value:
                self.db.execute(
                    "UPDATE pr_reviews SET pr_state=?,pr_observed_ns=? "
                    "WHERE github=? COLLATE NOCASE AND number=? AND pr_state IS ?",
                    (value, observed_ns, github, number, other),
                )
        self.db.execute(
            "UPDATE pr_reviews SET pr_observed_ns=? WHERE id=("
            "SELECT max(id) FROM pr_reviews WHERE github=? COLLATE NOCASE AND number=?) "
            "AND pr_observed_ns IS NOT ?",
            (observed_ns, github, number, observed_ns),
        )

        return value or "open"

    def current_mappings(self):
        scope = self.store.get(ACCOUNT)
        repos = account_targets(scope).values() if scope else self.destinations()
        return {(repo.id, repo.github, repo.base) for repo in repos}

    async def _refresh_targets(self, open_keys):
        """Process inventory matches immediately and rotate the bounded direct lookup budget."""
        mapped = list(self.current_mappings())
        database = self.store.directory / "opswatch.sqlite3"
        return await asyncio.to_thread(
            self._read_targets, database.as_uri() + "?mode=ro", mapped, open_keys, self._state_cursor
        )

    @staticmethod
    def _read_targets(uri, mapped, open_keys, cursor):
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
            return PullRequests._select_targets(db, mapped, open_keys, cursor)

    @staticmethod
    def _target_query(mapping):
        repository, github, base = mapping
        query = "SELECT number FROM pr_reviews WHERE github=? COLLATE NOCASE AND pr_state IS NOT 'merged'"
        if base:
            return query + " AND repository=? AND base=?", (github, repository, base)
        return query, (github,)

    @staticmethod
    def _direct_numbers(db, mapping, open_keys, lower, upper):
        query, params = PullRequests._target_query(mapping)
        query += " AND number>? AND number<=? ORDER BY number LIMIT 1"
        # Seek past every revision of the preceding PR in one index lookup.
        remaining = STATE_LOOKUPS_PER_SCAN
        while remaining and (row := db.execute(query, (*params, lower, upper)).fetchone()):
            lower = row[0]
            key = (mapping[1].casefold(), lower)
            if key not in open_keys:
                yield key
                remaining -= 1

    @staticmethod
    def _select_targets(db, mapped, open_keys, cursor):
        by_github = {}
        for mapping in sorted(mapped):
            by_github.setdefault(mapping[1].casefold(), []).append(mapping)
        matches = []
        for key in sorted(open_keys):
            for mapping in by_github.get(key[0], ()):
                query, params = PullRequests._target_query(mapping)
                if db.execute(query + " AND number=? LIMIT 1", (*params, key[1])).fetchone():
                    matches.append((key, mapping))
                    break

        direct = PullRequests._direct_targets(db, by_github, open_keys, cursor)
        return matches, list(islice(direct, STATE_LOOKUPS_PER_SCAN))

    @staticmethod
    def _target_ranges(repositories, cursor):
        """Walk the tail first, then wrap through the cursor exactly once."""
        repo, number = cursor or ("", 0)
        for github in repositories:
            if github >= repo:
                yield github, number if github == repo else 0, 2**63 - 1
        for github in repositories:
            if github > repo:
                break
            yield github, 0, number if github == repo else 2**63 - 1

    @staticmethod
    def _direct_targets(db, by_github, open_keys, cursor):
        for github, lower, upper in PullRequests._target_ranges(sorted(by_github), cursor):
            candidates = {}
            for mapping in by_github[github]:
                for key in PullRequests._direct_numbers(db, mapping, open_keys, lower, upper):
                    candidates.setdefault(key, mapping)
            yield from sorted(candidates.items())

    def _save_inventory_batch(self, batch, open_keys, since):
        with self.db as db:
            db.execute(BEGIN_IMMEDIATE)
            if read_state(db, AUTO_SINCE) != since:
                return False
            current = self.current_mappings()
            for key, mapping in batch:
                if mapping in current:
                    self._record_locked(*key, None, open_keys[key])
            return True

    async def _apply_inventory(self, matches, open_keys, since):
        for batch in batched(matches, STATE_BATCH_SIZE):
            if not await retry_write(self._save_inventory_batch, batch, open_keys, since):
                return
            # Let cancellation and heartbeats run only after releasing the write lock.
            await asyncio.sleep(0)

    async def _refresh_one(self, mapping, key, since, env):
        github, number = key
        repo, _ = self.destination(mapping[0])
        if (repo.id, repo.github, repo.base) != mapping or repo.github.casefold() != github:
            raise ValueError("Repository mapping changed")
        lookup_ns = time.time_ns()
        raw = await run(
            ["gh", "pr", "view", str(number), "--repo", repo.github, "--json", "url,state"],
            env=env,
            timeout=10,
        )
        info = json.loads(raw)
        expected = f"https://github.com/{github}/pull/{number}"
        if not isinstance(info, dict) or str(info.get("url")).casefold() != expected:
            raise ValueError("Unexpected PR identity")
        if info.get("state") not in ("OPEN", "MERGED", "CLOSED"):
            raise ValueError("Unexpected PR state")
        await retry_write(
            self.record_state, github, number, info["state"], lookup_ns, since=since, mapping=mapping
        )

    async def refresh_states(self, open_keys, since):
        """Absence from discovery alone cannot distinguish a merge from a draft or access loss."""
        env = _github_environment(repair_environment())
        failures = 0
        matches, direct = await self._refresh_targets(open_keys)
        await self._apply_inventory(matches, open_keys, since)
        for key, mapping in direct:
            if self.store.get(AUTO_SINCE) != since:
                break
            try:
                self._state_cursor = key
                await self._refresh_one(mapping, key, since, env)
            except (ValueError, OSError, RuntimeError):
                failures += 1
        if failures:
            logging.getLogger(__name__).warning("Could not refresh PR state for %d pull requests", failures)

    def _settings(self):
        current = self.config
        if path := self.config._source_path:
            try:
                current = Config.model_validate(yaml.safe_load(path.read_text()))
            except (ValueError, OSError, yaml.YAMLError):
                raise ValueError("Cannot verify saved review settings") from None
        return current

    def destinations(self):
        if not self.config.repair.enabled:
            return []
        return [
            repo
            for repo in _repositories(self._settings()).values()
            if repo in self.config.repair.repositories
        ]

    def destination(self, repository):
        current = self._settings()
        if scope := self.store.get(ACCOUNT):
            owned = account_targets(scope).get(repository)
            if not owned:
                raise ValueError("Choose a repository owned by the configured account")
            return owned, min(current.repair.max_reviews_per_day, self.config.repair.max_reviews_per_day)
        repo = _repositories(current).get(repository)
        if not repo or not self.config.repair.enabled or repo not in self.config.repair.repositories:
            raise ValueError("Choose a repository mapped to an enabled service")
        return repo, min(current.repair.max_reviews_per_day, self.config.repair.max_reviews_per_day)

    def configure_automatic(self, action):
        if action == "on" and not self.store.get(ACCOUNT) and not self.destinations():
            raise ValueError("Automatic reviews require an enabled service with a mapped repository")
        if action == "on":
            with self.db as db:
                db.execute(
                    "INSERT OR IGNORE INTO state(name,value) VALUES (?,?)",
                    (AUTO_SINCE, json.dumps(time.time())),
                )
        elif action == "off":
            with self.db as db:
                db.execute(BEGIN_IMMEDIATE)
                if self.store.get(ACCOUNT):
                    db.execute(
                        "UPDATE pr_reviews SET status='interrupted',updated=?,error=? "
                        "WHERE status IN ('queued','reviewing') AND auto_since IS NULL AND base=''",
                        (time.time(), MANUAL_WITHDRAWN),
                    )
                db.execute("DELETE FROM state WHERE name IN (?,?,?)", (AUTO_SINCE, ACCOUNT, "review_heads"))
                withdraw_publication(db)
                db.execute(
                    "UPDATE pr_reviews SET status='interrupted',updated=?,error=? "
                    "WHERE status='queued' AND auto_since IS NOT NULL",
                    (time.time(), "Automatic reviews were disabled."),
                )
        return auto_status(self.config, self.db)

    def reviewed_numbers(self, github):
        return {
            row[0]
            for row in self.db.execute(
                "SELECT number FROM pr_reviews WHERE github=? COLLATE NOCASE", (github,)
            )
        }

    def recorded(self, github, number, head):
        if self.db.execute(
            "SELECT 1 FROM pr_reviews WHERE github=? COLLATE NOCASE AND number=? "
            "AND (? IS NULL OR (coalesce(expected_head,head_sha)=? "
            "AND (status!='interrupted' OR started IS NOT NULL))) LIMIT 1",
            (github, number, head, head),
        ).fetchone():
            return True
        # Discovery can see a pushed fix before its worker records the receipt.
        # Only suppress that exact unsigned head while strict Nightly is active.
        if not head or not nightly_review_project():
            return False
        if not self.db.execute("PRAGMA table_info(review_fixes)").fetchone():
            return False
        own_fix = self.db.execute(
            "SELECT 1 FROM review_fixes WHERE status IN ('publishing','pushed') AND json_valid(payload) "
            "AND json_extract(payload,'$.commit_sha')=? AND json_extract(payload,'$.number')=? "
            "AND json_extract(payload,'$.github')=? COLLATE NOCASE LIMIT 1",
            (head, number, github),
        ).fetchone()
        return bool(own_fix) and self.signatures_required()

    def _reserve_existing(self, values, since, head):
        repository, github, base, number = values
        if since is not None and (self.store.get(AUTO_SINCE) != since or self.recorded(github, number, head)):
            return True, None
        if since is None and base:
            # A changed mapping cannot authorize an older queued target.
            self.db.execute(
                "UPDATE pr_reviews SET status='interrupted',updated=?,error='Review base changed.' "
                "WHERE repository=? AND github=? COLLATE NOCASE AND number=? AND base!=? AND status='queued'",
                (time.time(), repository, github, number, base),
            )
        # Account manual requests accept any base and only learn their
        # commit when the worker reads the PR. Keep their results local.
        existing = self.db.execute(
            "SELECT * FROM pr_reviews WHERE github=? COLLATE NOCASE AND number=? "
            "AND (?='' OR base=? OR (base='' AND repository=?)) "
            "AND status IN ('queued','reviewing') ORDER BY id DESC LIMIT 1",
            (github, number, base, base, repository),
        ).fetchone()
        if not existing:
            return False, None
        # Discovery reconciles queued heads under the inventory lock. Revisit
        # a new push on the next scan if another job is already executing.
        return True, _public(existing) if head is None else None

    def enqueue(self, repository, number, *, auto_since=None, expected_head=None, base=None, approval=None):
        if not isinstance(repository, str) or type(number) is not int or not 1 <= number <= 999999999:
            raise ValueError("Choose a repository and a valid pull request number")
        now = time.time()
        # Discovery owns the entire inventory, reservations and scan receipt transaction.
        nested = self.db.in_transaction
        with nullcontext(self.db) if nested else self.db as db:
            if not nested:
                db.execute(BEGIN_IMMEDIATE)
            repo, limit = self.destination(repository)
            publish = bool(
                auto_since is not None
                and approval
                and approval["post_comments"]
                and approval == self.store.get(ACCOUNT)
            )
            values = (repo.id, repo.github, repo.base or base or "", number)
            handled, request = self._reserve_existing(values, auto_since, expected_head)
            if handled:
                return request
            # An outstanding reservation survives downtime. Once the reviewers start,
            # their rolling window is measured from that instant, even after a crash.
            used = db.execute(
                "SELECT count(*) FROM pr_reviews WHERE started>? OR status IN ('queued','reviewing')",
                (now - 86400,),
            ).fetchone()[0]
            if used >= limit:
                raise DailyLimitReached("Daily PR review limit reached")
            lifecycle = self._last_observation(repo.github, number)
            row = db.execute(
                "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated,auto_since,"
                "expected_head,publish,pr_state,pr_observed_ns) "
                "VALUES(?,?,?,?,'queued',?,?,?,?,?,?,?) RETURNING *",
                (*values, now, now, auto_since, expected_head, int(publish), *lifecycle),
            ).fetchone()
            return _public(row)

    def claim(self):
        now = time.time()
        with self.db as db:
            row = db.execute(
                "UPDATE pr_reviews SET status='reviewing',updated=?,error=NULL WHERE id=("
                "SELECT id FROM pr_reviews WHERE status='queued' AND (error IS NULL OR updated<=?) "
                "AND (SELECT count(*) FROM pr_reviews WHERE started>?)<? "
                "ORDER BY id LIMIT 1) RETURNING *",
                (now, now - SCAN_INTERVAL, now - 86400, self.config.repair.max_reviews_per_day),
            ).fetchone()
            return dict(row) | {"id": f"PR-{row['id']:04d}"} if row else None

    def recover_interrupted(self):
        with self.db as db:
            # head_sha is committed at the inference boundary. A crashed GitHub
            # read can resume without consuming another review or budget slot.
            db.execute(
                "UPDATE pr_reviews SET status='queued',updated=?,error=NULL WHERE status='reviewing' "
                "AND auto_since=? AND head_sha IS NULL",
                (time.time(), self.store.get(AUTO_SINCE)),
            )
            db.execute(
                "UPDATE pr_reviews SET status='interrupted',updated=?,error=? WHERE status='reviewing'",
                (
                    time.time(),
                    "Worker stopped. Request another review to check the current PR.",
                ),
            )

    def _check_request(self, job):
        repo, limit = self.destination(job["repository"])
        if repo.github != job["github"] or (repo.base and repo.base != job["base"]):
            raise ValueError("PR destination changed. Request a new review.")
        if job["auto_since"] is not None and job["auto_since"] != self.store.get(AUTO_SINCE):
            raise ValueError("Automatic reviews were disabled.")
        return limit

    def signatures_required(self):
        # A worker must honor both the startup policy and a newly tightened saved policy.
        return self.config.repair.require_signed_commits or self._settings().repair.require_signed_commits

    def _review_config(self):
        # A running worker should honor a newly lowered ceiling without raising
        # the ceiling it started with. Higher budgets require a worker restart.
        active, saved = self.config.repair, self._settings().repair
        limits = {
            name: min(getattr(active, name), getattr(saved, name))
            for name in ("max_batches_per_review", "review_timeout_seconds")
        }
        limits["retry_review_citation"] = active.retry_review_citation and saved.retry_review_citation
        return self.config.model_copy(update={"repair": active.model_copy(update=limits)})

    def _start(self, job, identity, revision):
        with self.db as db:
            db.execute(BEGIN_IMMEDIATE)
            limit = self._check_request(job)
            now = time.time()
            if (
                db.execute("SELECT count(*) FROM pr_reviews WHERE started>?", (now - 86400,)).fetchone()[0]
                >= limit
            ):
                raise DailyLimitReached("Waiting for a review slot.")
            claimed = db.execute(
                "UPDATE pr_reviews SET head_sha=?,base_sha=?,started=? "
                "WHERE id=? AND status='reviewing' AND started IS NULL",
                (revision.head, revision.base, now, identity),
            ).rowcount
            if not claimed:
                raise ValueError("This review request is no longer active.")

    async def _revision(self, job, args, env, desktop_viewer):
        self._check_request(job)
        fields = (
            "url,state,isDraft,baseRefName,baseRefOid,headRefOid,"
            "changedFiles,additions,deletions,isCrossRepository"
        )
        if desktop_viewer:
            fields += ",author,commits"
        info, effective = await self.observe_pull(
            job["github"],
            job["number"],
            lambda: run(["gh", "pr", "view", *args, "--json", fields], env=env, timeout=60),
            since=job.get("auto_since"),
            review_id=int(job["id"][3:]),
        )
        _check_revision(job, info, effective, desktop_viewer)
        if desktop_viewer and self.signatures_required():
            await require_signatures(
                job["github"],
                job["number"],
                info,
                desktop_viewer,
                lambda argv: run(argv, env=env, timeout=30),
            )
            job["_signed_revision"] = (info["baseRefOid"], info["headRefOid"])
            self._check_request(job)
        return Revision(
            info["baseRefOid"],
            info["headRefOid"],
            info["changedFiles"],
            info["baseRefName"],
            info["additions"],
            info["deletions"],
        )

    async def _fetch_patch(self, job, args, env, desktop_viewer):
        revision = await self._revision(job, args, env, desktop_viewer)
        patch = await fetch_diff(job, args, env, revision, runner=run)
        if await self._revision(job, args, env, desktop_viewer) != revision:
            raise ValueError("PR changed while fetching the diff. Request a new review.")
        return revision, patch

    async def _review_runner(self, job, env):
        # Bind the selected runner and viewer once. Recheck authorship on the exact
        # fetched head before authorizing desktop access and between every batch.
        runner = review_runner(
            run,
            f"{job['github']} PR #{job['number']} · {job['id']}",
            ThreadLinks(self.store, job["id"]),
        )
        desktop_viewer = None
        if isinstance(runner, NightlyReviews):
            self._check_request(job)
            viewer = github_account(
                json.loads(await run(["gh", "api", "user", "--jq", "{login,id}"], env=env, timeout=30))
            )
            if not viewer:
                raise ValueError("Could not verify the signed-in GitHub account for Nightly.")
            desktop_viewer = viewer
        return runner, desktop_viewer

    async def _record_progress(self, identity, counts):
        active = await write_row(
            self.db,
            "UPDATE pr_reviews SET review_progress=?,updated=? WHERE id=? AND status='reviewing'",
            (json.dumps(counts), time.time(), identity),
        )
        if not active:
            raise ValueError("This review request is no longer active.")

    async def execute(self, job):
        args = [str(job["number"]), "--repo", job["github"]]
        env = _github_environment(repair_environment())
        identity = int(job["id"][3:])
        error, status, reviews = None, "blocked", []
        started = False
        metrics = ReviewMetrics()
        began = time.monotonic()
        try:
            runner, desktop_viewer = await self._review_runner(job, env)
            revision, patch = await self._fetch_patch(job, args, env, desktop_viewer)
            model = codex_model(self.config, self.store)

            def begin_review():
                nonlocal started
                if (
                    desktop_viewer
                    and self.signatures_required()
                    and job.get("_signed_revision") != (revision.base, revision.head)
                ):
                    raise ValueError("Signature policy changed. Request a new review.")
                self._start(job, identity, revision)
                started = True

            async def progress(counts, *, check_revision=False):
                await self._record_progress(identity, counts)
                if check_revision and await self._revision(job, args, env, desktop_viewer) != revision:
                    raise ValueError("PR changed between review batches. Request a new review.")

            # Published reviews never include private workspace preferences or incident context.
            context = {} if job["publish"] else {"preferences": review_preferences(self.db)}
            results = await review_patch(
                self._review_config(),
                model,
                patch,
                context,
                runner=runner,
                before_start=begin_review,
                allow_partial=True,
                on_progress=progress,
                metrics=metrics,
            )
            if await self._revision(job, args, env, desktop_viewer) != revision:
                raise ValueError("PR changed during review. Request a new review.")
            reviews, status = results, review_status(results)
        except asyncio.CancelledError:
            status, error = "interrupted", "Worker stopped during review."
            if not started and self._automatic_active(job):
                status, error = "queued", None
            raise
        except (ValueError, OSError, RuntimeError) as exc:
            status, error = self._failure(job, started, exc)
            if isinstance(exc, TimeoutError):
                metrics.note_stop("timeout")
        except (LookupError, TypeError, AttributeError, OverflowError, ExceptionGroup):
            # A malformed response from one reviewer must not cancel a concurrent scan
            # or trigger another paid run. Diagnostics may include private source.
            status, error, reviews = "blocked", "The review could not finish. Request a new review.", []
        finally:
            await write_row(
                self.db,
                "UPDATE pr_reviews SET status=?,updated=?,reviews=?,error=?,metrics=?,"
                "comment_status=CASE WHEN publish=1 THEN ? ELSE comment_status END "
                "WHERE id=? AND status='reviewing'",
                (
                    status,
                    time.time(),
                    json.dumps(reviews),
                    error,
                    metrics.record(status, job["created"], began, job["updated"], error=error),
                    _delivery(job, status),
                    identity,
                ),
            )

    def _failure(self, job, started, exc):
        if isinstance(exc, DailyLimitReached):
            return "queued", str(exc)
        # Only retry GitHub reads, never repeat a paid reviewer invocation.
        retry = not started and self._automatic_active(job)
        if isinstance(exc, _DraftPull) and retry:
            return "queued", "Waiting for this draft to become ready."
        if isinstance(exc, ValueError):
            return "blocked", str(exc) if type(exc) in (ValueError, _DraftPull) else "Invalid PR information."
        if retry and time.time() - job["created"] < 86400 and "exceeded the output limit" not in str(exc):
            return "queued", "GitHub read failed. Waiting to retry."
        return "blocked", "Could not read this PR. Check GitHub access and retry."

    def _automatic_active(self, job):
        return job["auto_since"] is not None and job["auto_since"] == self.store.get(AUTO_SINCE)


def _delivery(job, status):
    if not job["publish"] or status == "queued":
        return None
    return "pending" if status in {"passed", "partial", "changes_requested"} else "skipped"
