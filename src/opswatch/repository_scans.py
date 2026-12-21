"""On-demand security jobs share PR repository authorization, never PR budgets or publication."""

from __future__ import annotations

import json
import time

from .account_reviews import ACCOUNT, AUTO_SINCE, BEGIN_IMMEDIATE, read_state
from .security_scan import ScanFailure, scan_repository
from .storage import retry_write, write_row

ACTIVE = "('queued','preparing','scanning')"
QUEUE_FULL = "The security scan queue is full. Try again after a scan finishes."
_INTERRUPTED = "The review worker stopped. Queue another scan to check the latest commit."


def _public(row):
    return {
        "id": f"SC-{row['id']:04d}",
        "repository": row["repository"],
        "base": row["base"],
        "status": row["status"],
        "updated": row["updated"],
        "head_sha": row["head_sha"],
        "error": row["error"],
        **(json.loads(row["report"]) if row["report"] else {}),
    }


def scan_snapshot(db, repositories):
    if not repositories or db is None or not db.execute("PRAGMA table_info(repository_scans)").fetchone():
        return []
    generation = read_state(db, AUTO_SINCE) if read_state(db, ACCOUNT) else None
    visible = [[repo.id, repo.github, repo.base] for repo in repositories.values()]
    return [
        _public(row)
        for row in db.execute(
            f"""WITH scope AS (
                    SELECT json_extract(value,'$[0]') AS repository, json_extract(value,'$[1]') AS github,
                           json_extract(value,'$[2]') AS base FROM json_each(?)
                ), ranked AS (
                    SELECT s.*, row_number() OVER (ORDER BY id DESC) AS recent,
                           max(id) OVER (PARTITION BY repository, status IN {ACTIVE}) AS latest,
                           max(id) FILTER (WHERE report IS NOT NULL) OVER (PARTITION BY repository) AS result
                    FROM repository_scans s JOIN scope USING(repository,github,base)
                    WHERE s.account_since IS ?
                )
                SELECT * FROM ranked WHERE status IN {ACTIVE} OR recent<=20 OR id=latest OR id=result
                ORDER BY status IN {ACTIVE} DESC, id DESC""",
            (json.dumps(visible), generation),
        )
    ]


def relay_scan(scan):
    # Private file names, advisory details and package inventory stay on the worker.
    allowed = {
        "id",
        "repository",
        "base",
        "status",
        "updated",
        "head_sha",
        "error",
        "warnings",
        "files",
        "omitted_files",
        "omission_counts",
        "binary_files",
        "checked_assets",
        "configs",
        "database_updated",
        "manifests",
        "checked_manifests",
        "packages",
        "unresolved",
        "finding_count",
        "by_severity",
        "by_kind",
    }
    return {key: scan[key] for key in allowed if key in scan} | {"summary_only": True}


class RepositoryScans:
    def __init__(self, requests):
        self.requests, self.db = requests, requests.db
        with self.db as db:
            db.execute("""CREATE TABLE IF NOT EXISTS repository_scans (
                id INTEGER PRIMARY KEY, repository TEXT NOT NULL, github TEXT NOT NULL, base TEXT NOT NULL,
                account_since REAL, status TEXT NOT NULL, updated REAL NOT NULL, head_sha TEXT,
                report TEXT, error TEXT)""")

    def _scope(self):
        return self.requests.store.get(AUTO_SINCE) if self.requests.store.get(ACCOUNT) else None

    def enqueue(self, repository):
        with self.db as db:
            db.execute(BEGIN_IMMEDIATE)
            repo, _ = self.requests.destination(repository)
            identity = (repo.id, repo.github, repo.base, self._scope())
            existing = db.execute(
                "SELECT * FROM repository_scans WHERE repository=? AND github=? AND base=? "
                f"AND account_since IS ? AND status IN {ACTIVE}",
                identity,
            ).fetchone()
            if existing:
                return _public(existing)
            if (
                db.execute(f"SELECT count(*) FROM repository_scans WHERE status IN {ACTIVE}").fetchone()[0]
                >= 10
            ):
                raise ValueError(QUEUE_FULL)
            row = db.execute(
                "INSERT INTO repository_scans(repository,github,base,account_since,status,updated) "
                "VALUES(?,?,?,?,'queued',?) RETURNING *",
                (*identity, time.time()),
            ).fetchone()
            # Keep history bounded when a mapping changes branch or repository.
            db.execute(
                f"""WITH scope AS (
                    SELECT json_extract(value,'$[0]') AS repository, json_extract(value,'$[1]') AS github,
                           json_extract(value,'$[2]') AS base FROM json_each(?)
                ), current_scans AS (
                    SELECT id, repository, github, base, report IS NOT NULL AS has_report
                    FROM repository_scans JOIN scope USING(repository,github,base)
                    WHERE account_since IS ? AND status NOT IN {ACTIVE}
                )
                DELETE FROM repository_scans WHERE status NOT IN {ACTIVE}
                AND id NOT IN (SELECT id FROM repository_scans ORDER BY id DESC LIMIT 100)
                AND id NOT IN (SELECT max(id) FROM current_scans GROUP BY repository,github,base)
                AND id NOT IN (SELECT max(id) FROM current_scans WHERE has_report
                               GROUP BY repository,github,base)
                """,
                (json.dumps(list(self.requests.current_mappings())), identity[3]),
            )
            return _public(row)

    def recover_interrupted(self):
        with self.db as db:
            db.execute(
                "UPDATE repository_scans SET status='interrupted',updated=?,error=? "
                "WHERE status IN ('preparing','scanning')",
                (time.time(), _INTERRUPTED),
            )

    def claim(self):
        with self.db as db:
            return db.execute(
                "UPDATE repository_scans SET status='preparing',updated=? WHERE id=("
                "SELECT id FROM repository_scans WHERE status='queued' ORDER BY id LIMIT 1) RETURNING *",
                (time.time(),),
            ).fetchone()

    def _authorize(self, job):
        repo, _ = self.requests.destination(job["repository"])
        if (repo.github, repo.base, self._scope()) != (job["github"], job["base"], job["account_since"]):
            raise ValueError("Repository scope changed.")

    async def execute(self, job):
        def started(sha):
            with self.db as db:
                db.execute(BEGIN_IMMEDIATE)
                self._authorize(job)
                if not db.execute(
                    "UPDATE repository_scans SET status='scanning',updated=?,head_sha=? "
                    "WHERE id=? AND status='preparing'",
                    (time.time(), sha, job["id"]),
                ).rowcount:
                    raise ValueError("Scan was interrupted.")

        def save(result):
            with self.db as db:
                db.execute(BEGIN_IMMEDIATE)
                self._authorize(job)
                db.execute(
                    "UPDATE repository_scans SET status=?,updated=?,report=? "
                    "WHERE id=? AND status='scanning' AND head_sha=?",
                    (result["status"], time.time(), json.dumps(result), job["id"], result["head_sha"]),
                )

        try:
            self._authorize(job)
            result = await scan_repository(github=job["github"], base=job["base"], authorize=started)
            await retry_write(lambda: save(result))
            return
        except ValueError:
            status, error = "interrupted", "Repository access changed. Check review settings and retry."
        except ScanFailure as exc:
            status, error = "failed", str(exc)
        except Exception:
            # Bad input or failed tooling must not stop PR review or its delivery task.
            status, error = "failed", "The local security scan failed. Check the worker and retry."
        await write_row(
            self.db,
            "UPDATE repository_scans SET status=?,updated=?,error=? WHERE id=? "
            "AND status IN ('preparing','scanning')",
            (status, time.time(), error, job["id"]),
        )
