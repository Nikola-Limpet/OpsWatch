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
from .repairs import _github_environment, repair_environment
from .reviewers import review_patch, review_preferences, review_status
from .storage import Store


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
            "updated": row["updated"],
            "head_sha": row["head_sha"],
            "reviews": json.loads(row["reviews"]),
            "error": row["error"],
        }
    )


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
        "review_repositories": [{"id": repo.id, "github": repo.github} for repo in repos.values()],
        "pr_reviews": jobs,
    }


class PullRequests:
    def __init__(self, config: Config, store: Store):
        self.config, self.store, self.db = config, store, store.db
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS pr_reviews (
                id INTEGER PRIMARY KEY, repository TEXT NOT NULL, github TEXT NOT NULL,
                base TEXT NOT NULL, number INTEGER NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, head_sha TEXT,
                reviews TEXT NOT NULL DEFAULT '[]', error TEXT)""")

    def _destination(self, repository):
        current = self.config
        if path := self.config._source_path:
            try:
                current = Config.model_validate(yaml.safe_load(path.read_text()))
            except (ValueError, OSError, yaml.YAMLError):
                raise ValueError("Cannot verify saved review settings") from None
        repo = _repositories(current).get(repository)
        if not repo or not self.config.repair.enabled or repo not in self.config.repair.repositories:
            raise ValueError("Choose a repository mapped to an enabled service")
        return repo, min(current.repair.max_reviews_per_day, self.config.repair.max_reviews_per_day)

    def enqueue(self, repository, number):
        if not isinstance(repository, str) or type(number) is not int or not 1 <= number <= 999999999:
            raise ValueError("Choose a repository and a valid pull request number")
        repo, limit = self._destination(repository)
        now = time.time()
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            values = (repo.id, repo.github, repo.base, number)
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
                raise ValueError("Daily PR review limit reached")
            row = db.execute(
                "INSERT INTO pr_reviews(repository,github,base,number,status,created,updated) "
                "VALUES(?,?,?,?,'queued',?,?) RETURNING *",
                (*values, now, now),
            ).fetchone()
            return _public(row)

    def claim(self):
        with self.db as db:
            row = db.execute(
                "UPDATE pr_reviews SET status='reviewing',updated=? WHERE id=("
                "SELECT id FROM pr_reviews WHERE status='queued' ORDER BY id LIMIT 1) RETURNING *",
                (time.time(),),
            ).fetchone()
            return dict(row) | {"id": f"PR-{row['id']:04d}"} if row else None

    def recover_interrupted(self):
        with self.db as db:
            db.execute(
                "UPDATE pr_reviews SET status='interrupted',updated=?,error=? WHERE status='reviewing'",
                (
                    time.time(),
                    "Worker stopped. Request another review to check the current PR.",
                ),
            )

    async def execute(self, job):
        args = [str(job["number"]), "--repo", job["github"]]
        env = _github_environment(repair_environment())

        async def revision():
            repo, _ = self._destination(job["repository"])
            if (repo.github, repo.base) != (job["github"], job["base"]):
                raise ValueError("PR destination changed. Request a new review.")
            fields = "url,state,baseRefName,baseRefOid,headRefOid,changedFiles"
            info = json.loads(await run(["gh", "pr", "view", *args, "--json", fields], env=env, timeout=60))
            expected = f"https://github.com/{repo.github}/pull/{job['number']}"
            if (
                not isinstance(info, dict)
                or info.get("state") != "OPEN"
                or str(info.get("url")).casefold() != expected.casefold()
                or info.get("baseRefName") != repo.base
                or type(info.get("changedFiles")) is not int
                or info["changedFiles"] < 1
                or not all(
                    re.fullmatch("[a-f0-9]{40}", str(info.get(k))) for k in ("headRefOid", "baseRefOid")
                )
            ):
                raise ValueError("Expected an open PR targeting the configured base branch")
            return info["baseRefOid"], info["headRefOid"], info["changedFiles"]

        identity = int(job["id"][3:])
        error, status, reviews = None, "blocked", []
        try:
            revision_before = await revision()
            with self.db as db:
                db.execute("UPDATE pr_reviews SET head_sha=? WHERE id=?", (revision_before[1], identity))
            patch = await run(["gh", "pr", "diff", *args, "--color", "never"], env=env, timeout=120)
            if len(re.findall(r"^diff --git ", patch, re.MULTILINE)) != revision_before[2]:
                raise ValueError("The diff does not cover every changed file. Review manually.")
            if await revision() != revision_before:
                raise ValueError("PR changed while fetching the diff. Request a new review.")
            model = self.config.repair.model or self.store.get("agent_model", self.config.agent.model)
            results = await review_patch(
                self.config, model, patch, {"preferences": review_preferences(self.db)}, runner=run
            )
            if await revision() != revision_before:
                raise ValueError("PR changed during review. Request a new review.")
            reviews, status = results, review_status(results)
        except asyncio.CancelledError:
            status, error = "interrupted", "Worker stopped during review."
            raise
        except (ValueError, OSError, RuntimeError) as exc:
            error = (
                str(exc)
                if type(exc) is ValueError
                else "Could not read this PR. Check GitHub access and retry."
            )
        finally:
            with self.db as db:
                db.execute(
                    "UPDATE pr_reviews SET status=?,updated=?,reviews=?,error=? "
                    "WHERE id=? AND status='reviewing'",
                    (status, time.time(), json.dumps(reviews), error, identity),
                )
