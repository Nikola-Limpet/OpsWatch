"""Durable, read-only review requests for GitHub PRs in monitored repositories."""

from __future__ import annotations

import asyncio
import json
import re
import time

import yaml

from .config import Config
from .process import run
from .redact import sanitize
from .repairs import DailyLimitReached, _github_environment, repair_environment
from .reviewers import review_patch, review_preferences, review_status
from .storage import Store

AUTO_SINCE = "auto_review_since"
SCAN_INTERVAL = 120


class _DraftPull(ValueError):
    """An automatic candidate moved back to draft while it was queued."""


def _repositories(config):
    if not config.repair.enabled:
        return {}
    enabled = {target.repair_repo for target in config.targets if target.enabled}
    return {repo.id: repo for repo in config.repair.repositories if repo.id in enabled}


def _public(row):
    return sanitize(
        {
            "id": f"PR-{row['id']:04d}",
            "repository": row["repository"],
            "number": row["number"],
            "pr_url": f"https://github.com/{row['github']}/pull/{row['number']}",
            "status": row["status"],
            "automatic": "auto_since" in row.keys() and row["auto_since"] is not None,
            "updated": row["updated"],
            "head_sha": row["head_sha"],
            "reviews": json.loads(row["reviews"]),
            "error": row["error"],
        }
    )


def auto_status(config, db):
    state = {}
    if db is not None:
        state = {
            key: json.loads(value)
            for key, value in db.execute(
                "SELECT name,value FROM state WHERE name IN (?,?)", (AUTO_SINCE, "auto_review_scan")
            )
        }
    since = state.get(AUTO_SINCE)
    scan = state.get("auto_review_scan") or {}
    return {
        "enabled": config.repair.enabled and since is not None,
        "enabled_since": since,
        "interval_seconds": SCAN_INTERVAL,
        "max_per_day": config.repair.max_reviews_per_day,
        "last_scan": scan if since is not None and scan.get("since") == since else None,
    }


def review_snapshot(config, db):
    repos = _repositories(config)
    jobs = []
    if (
        repos
        and db is not None
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pr_reviews'").fetchone()
    ):
        # Keep active work even when many newer jobs have finished. Exclude historical
        # mappings before selecting the newest results.
        mapped = ",".join("(?,?,?)" for _ in repos)
        params = [value for r in repos.values() for value in (r.id, r.github, r.base)]
        rows = db.execute(
            f"WITH mapped(repository,github,base) AS (VALUES {mapped}), "
            "visible AS (SELECT r.* FROM pr_reviews r JOIN mapped USING(repository,github,base)) "
            "SELECT * FROM visible WHERE status IN ('queued','reviewing') "
            "OR id IN (SELECT id FROM visible ORDER BY id DESC LIMIT 20) ORDER BY id DESC",
            params,
        )
        jobs = [_public(row) for row in rows]
    return {
        "auto_reviews": auto_status(config, db),
        "review_repositories": [{"id": repo.id, "github": repo.github} for repo in repos.values()],
        "pr_reviews": jobs,
    }


class PullRequests:
    def __init__(self, config: Config, store: Store):
        self.config, self.store, self.db = config, store, store.db
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("""CREATE TABLE IF NOT EXISTS pr_reviews (
                id INTEGER PRIMARY KEY, repository TEXT NOT NULL, github TEXT NOT NULL,
                base TEXT NOT NULL, number INTEGER NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, head_sha TEXT,
                reviews TEXT NOT NULL DEFAULT '[]', error TEXT, auto_since REAL)""")
            if "auto_since" not in {row[1] for row in self.db.execute("PRAGMA table_info(pr_reviews)")}:
                self.db.execute("ALTER TABLE pr_reviews ADD COLUMN auto_since REAL")
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS pr_reviews_pull ON pr_reviews(github COLLATE NOCASE,number)"
            )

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

    def _destination(self, repository):
        current = self._settings()
        repo = _repositories(current).get(repository)
        if not repo or not self.config.repair.enabled or repo not in self.config.repair.repositories:
            raise ValueError("Choose a repository mapped to an enabled service")
        return repo, min(current.repair.max_reviews_per_day, self.config.repair.max_reviews_per_day)

    def configure_automatic(self, action):
        if action == "on" and not self.destinations():
            raise ValueError("Automatic reviews require an enabled service with a mapped repository")
        if action == "on":
            with self.db as db:
                db.execute(
                    "INSERT OR IGNORE INTO state(name,value) VALUES (?,?)",
                    (AUTO_SINCE, json.dumps(time.time())),
                )
        elif action == "off":
            with self.db as db:
                db.execute("DELETE FROM state WHERE name=?", (AUTO_SINCE,))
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

    def enqueue(self, repository, number, *, auto_since=None):
        if not isinstance(repository, str) or type(number) is not int or not 1 <= number <= 999999999:
            raise ValueError("Choose a repository and a valid pull request number")
        repo, limit = self._destination(repository)
        now = time.time()
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            values = (repo.id, repo.github, repo.base, number)
            # A manual review, including one that just completed, also counts as discovery.
            if auto_since is not None and (
                self.store.get(AUTO_SINCE) != auto_since
                or db.execute(
                    "SELECT 1 FROM pr_reviews WHERE github=? COLLATE NOCASE AND number=? LIMIT 1",
                    (repo.github, number),
                ).fetchone()
            ):
                return None
            existing = db.execute(
                "SELECT * FROM pr_reviews WHERE repository=? AND github=? AND base=? AND number=? "
                "AND status IN ('queued','reviewing')",
                values,
            ).fetchone()
            if existing:
                return _public(existing)
            if (
                db.execute("SELECT count(*) FROM pr_reviews WHERE created>?", (now - 86400,)).fetchone()[0]
                >= limit
            ):
                raise DailyLimitReached("Daily PR review limit reached")
            row = db.execute(
                "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated,auto_since) "
                "VALUES(?,?,?,?,'queued',?,?,?) RETURNING *",
                (*values, now, now, auto_since),
            ).fetchone()
            return _public(row)

    def claim(self):
        now = time.time()
        with self.db as db:
            row = db.execute(
                "UPDATE pr_reviews SET status='reviewing',updated=?,error=NULL WHERE id=("
                "SELECT id FROM pr_reviews WHERE status='queued' AND (error IS NULL OR updated<=?) "
                "ORDER BY id LIMIT 1) RETURNING *",
                (now, now - SCAN_INTERVAL),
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
        repo, _ = self._destination(job["repository"])
        if (repo.github, repo.base) != (job["github"], job["base"]):
            raise ValueError("PR destination changed. Request a new review.")
        if job["auto_since"] is not None and job["auto_since"] != self.store.get(AUTO_SINCE):
            raise ValueError("Automatic reviews were disabled.")

    async def _revision(self, job, args, env):
        self._check_request(job)
        fields = "url,state,isDraft,baseRefName,baseRefOid,headRefOid,changedFiles"
        info = json.loads(await run(["gh", "pr", "view", *args, "--json", fields], env=env, timeout=60))
        expected = f"https://github.com/{job['github']}/pull/{job['number']}"
        if (
            not isinstance(info, dict)
            or info.get("state") != "OPEN"
            or str(info.get("url")).casefold() != expected.casefold()
            or info.get("baseRefName") != job["base"]
            or type(info.get("changedFiles")) is not int
            or info["changedFiles"] < 1
            or not all(re.fullmatch("[a-f0-9]{40}", str(info.get(k))) for k in ("headRefOid", "baseRefOid"))
        ):
            raise ValueError("Expected an open PR targeting the configured base branch")
        if job["auto_since"] is not None and info.get("isDraft") is not False:
            raise _DraftPull("Automatic reviews require a PR ready for review.")
        return info["baseRefOid"], info["headRefOid"], info["changedFiles"]

    async def _fetch_patch(self, job, args, env):
        revision = await self._revision(job, args, env)
        patch = await run(["gh", "pr", "diff", *args, "--color", "never"], env=env, timeout=120)
        if len(re.findall(r"^diff --git ", patch, re.MULTILINE)) != revision[2]:
            raise ValueError("The diff does not cover every changed file. Review manually.")
        if await self._revision(job, args, env) != revision:
            raise ValueError("PR changed while fetching the diff. Request a new review.")
        return revision, patch

    async def execute(self, job):
        args = [str(job["number"]), "--repo", job["github"]]
        env = _github_environment(repair_environment())
        identity = int(job["id"][3:])
        error, status, reviews = None, "blocked", []
        started = False
        try:
            revision, patch = await self._fetch_patch(job, args, env)
            model = self.config.repair.model or self.store.get("agent_model", self.config.agent.model)
            self._check_request(job)
            with self.db as db:
                db.execute("UPDATE pr_reviews SET head_sha=? WHERE id=?", (revision[1], identity))
            started = True
            results = await review_patch(
                self.config, model, patch, {"preferences": review_preferences(self.db)}, runner=run
            )
            if await self._revision(job, args, env) != revision:
                raise ValueError("PR changed during review. Request a new review.")
            reviews, status = results, review_status(results)
        except asyncio.CancelledError:
            status, error = "interrupted", "Worker stopped during review."
            if not started and self._automatic_active(job):
                status, error = "queued", None
            raise
        except (ValueError, OSError, RuntimeError) as exc:
            status, error = self._failure(job, started, exc)
        finally:
            with self.db as db:
                db.execute(
                    "UPDATE pr_reviews SET status=?,updated=?,reviews=?,error=? "
                    "WHERE id=? AND status='reviewing'",
                    (status, time.time(), json.dumps(reviews), error, identity),
                )

    def _failure(self, job, started, exc):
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
