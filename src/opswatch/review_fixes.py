"""Fix a saved PR review locally, then push one validated commit to the same PR branch."""

from __future__ import annotations

import json
import logging
import re
import shlex
import sqlite3
import time
import uuid
from functools import partial
from types import SimpleNamespace

from .account_reviews import ACCOUNT, AUTO_SINCE
from .repair_feedback import actionable_findings
from .repairs import (
    GITHUB_GIT,
    LOCK_FOR_UPDATE,
    RUNNING,
    DailyLimitReached,
    Repairs,
    RepairWorker,
    _commit_patch,
    repair_environment,
)
from .reviews import PullRequests, review_snapshot

AUTO_FIXES = "automatic_pr_fixes"

REVIEW_REF = re.compile(r"PR-[0-9]{4,17}", re.ASCII)
FIX_LIMIT = "Daily PR fix limit reached"
FIX_CONFLICT = "Another fix for this pull request is already running."
FIX_MISSING = "Review not found in the recent history. Refresh Agent reviews and try again."
FIX_FINISHED = "This review already has a pushed fix. Review the new commit."
FIX_OUTDATED = "This review is out of date. Use the latest review of this pull request."
FIX_NOT_NEEDED = "Only a review that requested changes can be fixed."
FIX_ERRORS = frozenset({FIX_LIMIT, FIX_CONFLICT, FIX_MISSING, FIX_FINISHED, FIX_OUTDATED, FIX_NOT_NEEDED})
# The evidence sanitizer keeps 20 list entries, so a larger request would lose findings silently.
MAX_FINDINGS = 20
FIX_REJECTED = (
    "GitHub did not accept the push. The branch may have newer commits or be protected. "
    "The validated commit remains in the local worktree."
)
_SHA = re.compile(r"[a-f0-9]{40}")


def configured_steps(config, github: str, base: str | None = None):
    """Find local setup and checks. A repository known only by its account has none."""
    matches = [r for r in config.repair.repositories if r.github.casefold() == github.casefold()]
    repo = next((r for r in matches if r.base == base), matches[0] if matches else None)
    return (repo.setup, repo.checks) if repo else ([], [])


def _github(review: dict) -> str:
    return "/".join(review["pr_url"].split("/")[3:5])


def fix_snapshot(config, db, reviews: list[dict]) -> dict[str, dict]:
    """Say which visible reviews can be fixed, and give the latest attempt at each."""
    if not config.repair.enabled:
        return {}
    latest = {}
    if db is not None and db.execute(f"PRAGMA table_info({ReviewFixes.TABLE})").fetchone():
        refs = json.dumps([review["id"] for review in reviews])
        rows = db.execute(
            f"SELECT * FROM {ReviewFixes.TABLE} WHERE id IN (SELECT max(id) FROM {ReviewFixes.TABLE} "
            "WHERE incident IN (SELECT value FROM json_each(?)) GROUP BY incident)",
            (refs,),
        )
        latest = {row["incident"]: ReviewFixes.decode(row) for row in rows}
    result = {}
    for review in reviews:
        job = latest.get(review["id"])
        if review["status"] != "changes_requested" and not job:
            continue
        _, checks = configured_steps(config, _github(review))
        result[review["id"]] = {
            "available": not _unavailable(review, job),
            "checks": len(checks),
            "job": job,
        }
    return result


def _unavailable(review: dict, job: dict | None) -> str:
    if review["status"] != "changes_requested" or not _SHA.fullmatch(str(review["head_sha"])):
        return FIX_NOT_NEEDED
    if review["superseded"]:
        return FIX_OUTDATED
    if job and job["status"] == "pushed":
        return FIX_FINISHED
    return FIX_CONFLICT if job and job["status"] in RUNNING | {"queued"} else ""


class ReviewFixes(Repairs):
    """The repair queue's lifecycle, for PR reviews. ``incident`` holds the review reference."""

    TABLE, PREFIX, LABEL = "review_fixes", "FX", "Fix"

    def __init__(self, config, store):
        super().__init__(config, store)
        self.requests = PullRequests(config, store)

    def automatic_scope(self):
        setting = self.store.get(AUTO_FIXES)
        scope = self.store.get(ACCOUNT)
        if (
            setting
            and scope
            and setting["since"] == self.store.get(AUTO_SINCE)
            and setting["account"] == scope["account"]
        ):
            return setting
        return None

    def configure_pr_fixes(self, action):
        if action == "off":
            self.store.set(AUTO_FIXES, None)
        elif action == "on" and not self.automatic_scope():
            scope = self.store.get(ACCOUNT)
            since = self.store.get(AUTO_SINCE)
            if not self.config.repair.enabled or not scope or since is None:
                raise ValueError("Enable repairs and automatic account reviews first")
            self.store.set(AUTO_FIXES, {"account": scope["account"], "since": since, "id": uuid.uuid4().hex})
        setting = self.automatic_scope()
        return {
            "enabled": bool(setting),
            "account": setting["account"] if setting else None,
            "max_per_day": self.config.repair.max_per_day,
        }

    def _current(self, row, setting):
        if not row or not setting or setting != self.automatic_scope():
            return False
        key = f"{row['github'].casefold()}#{row['number']}"
        head = self.store.get("review_heads", {}).get(key)
        return bool(
            row["auto_since"] == setting["since"]
            and row["status"] == "changes_requested"
            and ("pr_state" not in row.keys() or row["pr_state"] is None)
            and head
            and head[0] == row["head_sha"] == row["expected_head"]
            and _SHA.fullmatch(str(row["head_sha"]))
            and not self.store.db.execute(
                "SELECT 1 FROM pr_reviews WHERE github=? COLLATE NOCASE AND number=? AND id>?",
                (row["github"], row["number"], row["id"]),
            ).fetchone()
        )

    def schedule_pr_fixes(self):
        setting = self.automatic_scope()
        if not setting or not self.config.repair.enabled:
            return
        # Use the durable history, not the dashboard's truncated list. One attempt
        # per reviewed head, including after cancellation or a worker restart.
        candidates = self.store.db.execute(
            """SELECT r.id FROM pr_reviews r WHERE auto_since=? AND status='changes_requested'
            AND NOT EXISTS (SELECT 1 FROM pr_reviews n WHERE n.github=r.github COLLATE NOCASE
                AND n.number=r.number AND n.id>r.id)
            AND NOT EXISTS (SELECT 1 FROM review_fixes f WHERE f.incident=printf('PR-%04d',r.id))
            ORDER BY r.id""",
            (setting["since"],),
        ).fetchall()
        for row in candidates:
            try:
                self.enqueue(f"PR-{row['id']:04d}", "automatic", automatic=setting)
            except DailyLimitReached:
                break
            except ValueError as exc:
                logging.getLogger(__name__).debug(
                    "Skipping automatic PR fix %s (%s)", row["id"], type(exc).__name__
                )

    def enqueue(self, ref: str, user: str, repository=None, *, automatic=None):
        if not self.config.repair.enabled:
            raise ValueError("Repairs are not enabled")
        if not isinstance(ref, str) or not REVIEW_REF.fullmatch(ref):
            raise ValueError(FIX_MISSING)
        now = time.time()
        with self.store.db as db:
            db.execute(LOCK_FOR_UPDATE)
            config = self._execution_config()
            if config is None or not config.repair.enabled:
                raise ValueError("Cannot verify saved repair settings or repairs are disabled")
            if automatic:
                row = db.execute("SELECT * FROM pr_reviews WHERE id=?", (int(ref[3:]),)).fetchone()
                if not self._current(row, automatic):
                    return None
                review = dict(
                    row,
                    id=ref,
                    superseded=False,
                    pr_url=f"https://github.com/{row['github']}/pull/{row['number']}",
                )
            else:
                reviews = review_snapshot(config, db)["pr_reviews"]
                review = next((item for item in reviews if item["id"] == ref), None)
            if not review:
                raise ValueError(FIX_MISSING)
            active = [
                self.decode(row)
                for row in db.execute(
                    f"SELECT * FROM {self.TABLE} WHERE json_extract(payload,'$.number')=? "
                    "AND json_extract(payload,'$.github')=? COLLATE NOCASE ORDER BY id DESC",
                    (review["number"], _github(review)),
                )
            ]
            if automatic and any(job["head_sha"] == review["head_sha"] for job in active):
                return None
            # A repeated click returns the same work instead of starting another agent.
            for job in active:
                if job["status"] in RUNNING | {"queued"}:
                    if job["incident"] == ref:
                        return job
                    raise ValueError(FIX_CONFLICT)
            latest = next((job for job in active if job["incident"] == ref), None)
            if reason := _unavailable(review, latest):
                raise ValueError(reason)
            repo, _ = self.requests.destination(review["repository"])
            # A request refused before checkout, such as a PR from a fork, used no agent.
            used = db.execute(
                f"SELECT count(*) FROM {self.TABLE} WHERE created>? AND "
                "(status='queued' OR status=? OR json_extract(payload,'$.base_sha') IS NOT NULL)",
                (now - 86400, "preparing"),
            ).fetchone()[0]
            if used >= min(self.config.repair.max_per_day, config.repair.max_per_day):
                raise DailyLimitReached(FIX_LIMIT)
            payload = {
                "requested_by": user,
                **({"automatic_scope": automatic} if automatic else {}),
                "evidence": {},
                "github": repo.github,
                "number": review["number"],
                "head_sha": review["head_sha"],
                "branch": f"opswatch/pr-{review['number']}-{uuid.uuid4().hex[:8]}",
            }
            cursor = db.execute(
                f"INSERT INTO {self.TABLE}(incident,repository,status,created,updated,payload) "
                "VALUES (?,?,'queued',?,?,?)",
                (ref, repo.id, now, now, json.dumps(payload)),
            )
            return self.get(f"{self.PREFIX}-{cursor.lastrowid:04d}")

    def review(self, job):
        """Read the exact saved review. Its text never comes from the browser."""
        return self.store.db.execute(
            "SELECT * FROM pr_reviews WHERE id=? AND github=? COLLATE NOCASE AND number=? AND head_sha=? "
            "AND status='changes_requested'",
            (int(job["incident"][3:]), job["github"], job["number"], job["head_sha"]),
        ).fetchone()

    def findings(self, job) -> list[dict]:
        review = self.review(job)
        return actionable_findings(json.loads(review["reviews"]))[:MAX_FINDINGS] if review else []

    def _execution_skip_reason(self, job, *, reviewing=False) -> str | None:
        config = self._execution_config()
        if config is None:
            return "Cannot verify saved repair settings"
        if not self.config.repair.enabled or not config.repair.enabled:
            return "Repairs are disabled"
        if job.get("automatic_scope") and not self._current(self.review(job), job["automatic_scope"]):
            return "Automatic PR fixes were disabled or the reviewed commit changed"
        if not self.review(job):
            return "The saved review is no longer available"
        try:
            repo, _ = self.requests.destination(job["repository"])
        except ValueError:
            return "The repository is outside the current review scope"
        if repo.github.casefold() != job["github"].casefold():
            return "The repository is outside the current review scope"
        return None


class ReviewFixWorker(RepairWorker):
    UNPUBLISHED = "Nothing was pushed."

    def __init__(self, config, store):
        self.config, self.store = config, store
        self.jobs = ReviewFixes(config, store)

    def _repository(self, job):
        # Use the saved settings. A newly added check must not be skipped until a restart.
        config = self.jobs._execution_config()
        review = self.jobs.review(job)
        if config is None or review is None:
            raise ValueError("Cannot verify the saved review or repair settings")
        setup, checks = configured_steps(config, job["github"], review["base"])
        return SimpleNamespace(github=job["github"], base=review["base"], setup=setup, checks=checks)

    def _assignment(self, job):
        findings = self.jobs.findings(job)
        if not findings:
            raise ValueError("The saved review has no findings to fix")
        context = {"pull_request": {"number": job["number"], "reviewed_commit": job["head_sha"]}}
        return "opswatch-review-fix", context, findings

    def _review_context(self, job):
        return {
            "change": "A follow-up commit on an open pull request. The rest of that pull request "
            "is reviewed separately."
        }

    async def _pull(self, job, repo, command, github_env) -> dict:
        """Confirm the PR is open, in this repository, and still at the reviewed commit."""
        fields = "url,state,isDraft,isCrossRepository,headRefName,headRefOid,baseRefName,author,commits"
        info = json.loads(
            await command(
                ["gh", "pr", "view", str(job["number"]), "--repo", repo.github, "--json", fields],
                environment=github_env,
            )
        )
        expected = f"https://github.com/{repo.github}/pull/{job['number']}"
        if not isinstance(info, dict) or str(info.get("url")).casefold() != expected.casefold():
            raise ValueError(f"Could not verify the pull request. {self.UNPUBLISHED}")
        if info.get("state") != "OPEN":
            raise ValueError(f"The pull request is no longer open. {self.UNPUBLISHED}")
        if job.get("automatic_scope") and info.get("isDraft") is not False:
            raise ValueError(f"Automatic fixes require a ready pull request. {self.UNPUBLISHED}")
        if info.get("isCrossRepository") is not False:
            raise ValueError(f"The pull request comes from a fork. Fix it locally. {self.UNPUBLISHED}")
        if info.get("headRefOid") != job["head_sha"]:
            raise ValueError(f"The pull request has newer commits. Review it again. {self.UNPUBLISHED}")
        # Setup and checks run the branch's code on this machine. Only run code the
        # signed-in account wrote: another collaborator's PR is fixed locally by hand.
        login = (await self._account(command, github_env))[0].casefold()
        if job.get("automatic_scope") and login != job["automatic_scope"]["account"].casefold():
            raise ValueError(f"The signed-in account changed. {self.UNPUBLISHED}")
        commits = info.get("commits")
        if job.get("automatic_scope"):
            # GitHub can truncate the inline commit list. Require independent
            # confirmation of its length and the exact reviewed base and head.
            summary = json.loads(
                await command(
                    [
                        "gh",
                        "api",
                        f"repos/{repo.github}/pulls/{job['number']}",
                        "--jq",
                        "{count:.commits,head:.head.sha,base:.base.sha}",
                    ],
                    environment=github_env,
                )
            )
            review = self.jobs.review(job)
            if (
                not review
                or not review["base_sha"]
                or not isinstance(commits, list)
                or summary != {"count": len(commits), "head": job["head_sha"], "base": review["base_sha"]}
                or any(
                    not isinstance(c, dict)
                    or not isinstance(c.get("authors"), list)
                    or not c["authors"]
                    or any(not isinstance(a, dict) for a in c["authors"])
                    for c in commits
                )
            ):
                raise ValueError(
                    f"Cannot confirm the reviewed base and complete commit list. {self.UNPUBLISHED}"
                )
        authors = [
            str(author.get("login") or "").casefold()
            for commit in commits
            if isinstance(commits, list) and isinstance(commit, dict)
            for author in (commit.get("authors") or [{}])
            if isinstance(author, dict)
        ]
        if (
            str((info.get("author") or {}).get("login") or "").casefold() != login
            or not isinstance(commits, list)
            or not commits
            # gh lists at most 100 commits. A longer list may hide another author.
            or len(commits) >= 100
            or not authors
            or any(author != login for author in authors)
        ):
            raise ValueError(
                f"Only pull requests whose commits are all by the signed-in account can be fixed here. "
                f"{self.UNPUBLISHED}"
            )
        if repo.base and info.get("baseRefName") != repo.base:
            raise ValueError(f"The pull request now targets another branch. {self.UNPUBLISHED}")
        if not info.get("headRefName") or info["headRefName"] == info.get("baseRefName"):
            raise ValueError(f"Could not verify the pull request branch. {self.UNPUBLISHED}")
        return info

    async def _checkout(self, job, repo, command, tree, github_env, remote):
        gitdir = tree.parent / "repository.git"
        access = await self._verify_access(repo, command, github_env)
        pull = await self._pull(job, repo, command, github_env)
        head = pull["headRefName"]
        default = (access.get("defaultBranchRef") or {}).get("name")
        configured = {
            item.base
            for item in self.config.repair.repositories
            if item.github.casefold() == repo.github.casefold()
        }
        # A push here can deploy. Only a feature branch may receive an agent's commit.
        if not default or head in configured | {default}:
            raise ValueError(f"The pull request branch is a main branch. {self.UNPUBLISHED}")
        if not self.jobs.checkpoint(job):
            return None
        await command(
            [*GITHUB_GIT, "clone", "--bare", "--single-branch", "--branch", head, remote, str(gitdir)],
            300,
            environment=github_env,
        )
        git = ["git", "--git-dir", str(gitdir)]
        tip = (await command([*git, "rev-parse", f"refs/heads/{head}"])).strip()
        if tip != job["head_sha"]:
            raise ValueError(f"The pull request has newer commits. Review it again. {self.UNPUBLISHED}")
        if not self.jobs.checkpoint(job):
            return None
        await command([*git, "worktree", "add", "-b", job["branch"], str(tree), tip])
        job["head_ref"] = head
        self.jobs.update(job["id"], "preparing", worktree=str(tree), base_sha=tip, head_ref=head)
        return tip

    async def _account(self, command, github_env) -> tuple[str, int]:
        user = json.loads(await command(["gh", "api", "user"], environment=github_env))
        login, number = user.get("login"), user.get("id")
        if type(number) is not int or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", str(login)):
            raise ValueError(f"Could not verify the signed-in GitHub account. {self.UNPUBLISHED}")
        return login, number

    async def _identity(self, command, github_env) -> dict[str, str]:
        # The operator's Git email can be private. Publish GitHub's no-reply address instead.
        login, number = await self._account(command, github_env)
        email = f"{number}+{login}@users.noreply.github.com"
        return {
            f"GIT_{role}_{field}": value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", login), ("EMAIL", email))
        }

    async def _publish(self, job, repo, command, tree, base, patch, github_env, remote):
        paths, staged = patch
        identity = await self._identity(command, github_env)
        commit = await _commit_patch(
            partial(command, environment={**repair_environment(), **identity}),
            tree,
            base,
            job["branch"],
            staged,
            f"fix: address review findings on #{job['number']}",
        )
        pull = await self._pull(job, repo, command, github_env)
        if pull["headRefName"] != job["head_ref"]:
            raise ValueError(f"The pull request branch was renamed. {self.UNPUBLISHED}")
        publication = {
            "changed_files": paths,
            "checks": [shlex.join(argv) for argv in repo.checks],
            "commit_sha": commit,
            "reviewed_tree": staged,
        }
        if not self.jobs.checkpoint(job, publish=publication):
            return
        branch = f"refs/heads/{job['head_ref']}"
        # The commit's only parent is the reviewed head. The lease rejects the push if the
        # branch moved in either direction, so this can never replace someone else's commit.
        lease = f"--force-with-lease={branch}:{base}"
        push = ["push", "--no-follow-tags", lease, remote, f"{commit}:{branch}"]
        try:
            await command([*GITHUB_GIT, *push], 180, tree, environment=github_env)
        except (RuntimeError, TimeoutError):
            # The connection can fail after GitHub accepts the commit. Read the branch to find out.
            # If this read fails too, the job stays interrupted during publication.
            listed = await command([*GITHUB_GIT, "ls-remote", remote, branch], environment=github_env)
            if listed.split("\t")[0] != commit:
                self.jobs.update(job["id"], "blocked", error=FIX_REJECTED)
                return
        self.jobs.update(job["id"], "pushed", pr_url=pull["url"])
        self._request_review(job, pull)

    def _request_review(self, job, pull):
        """Check the whole PR again, unless account coverage already reviews new commits."""
        automatic = self.store.get(ACCOUNT) and self.store.get(AUTO_SINCE) is not None
        if automatic and pull.get("isDraft") is False:
            note = "An automatic review of the new commit follows."
        else:
            try:
                request = self.jobs.requests.enqueue(job["repository"], job["number"])
                note = f"Review {request['id']} of the new commit is queued."
            except (ValueError, sqlite3.Error):
                note = "Request another review to check the new commit."
        # The commit is already public. A failure to save this note must not change the outcome.
        try:
            self.jobs.update(job["id"], "pushed", review_note=note)
        except sqlite3.Error:
            pass
