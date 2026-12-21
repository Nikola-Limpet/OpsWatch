"""Read-only post-merge deployment verification, incident timelines, and recurrence tracking."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any, NamedTuple

from .config import Config, Target
from .health import applicable, monitor_status, recent_sample
from .redact import sanitize, sanitizing_batch
from .storage import MERGED_ORDER, QUIET_KINDS, Store

_COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_GITHUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")

STATUS_LABELS = {
    "in_progress": "Repair in progress",
    "awaiting_deployment": "Awaiting deployment",
    "unknown": "Deployment link unknown",
    "awaiting_verification": "Awaiting verification",
    "coverage_incomplete": "Incomplete coverage",
    "monitor_stopped": "Monitor stopped",
    "probe_failed": "Probe failed",
    "rolled_back": "Rolled back",
    "manual_verification_required": "Needs manual verification",
    "verified": "Verified recovery",
    "recurred": "Failure recurred",
}


def valid_sha(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if _COMMIT_SHA.fullmatch(cleaned):
            return cleaned
    return None


def _valid_repo(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip().removesuffix(".git")
        if _GITHUB_REPO.fullmatch(cleaned):
            return cleaned
    return None


def _positive_time(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def target_environment(target: Target | None, fallback: str = "production") -> str:
    if target is None:
        return sanitize(fallback or "production")
    env = target.environment_name or (target.environment if len(target.environment) < 30 else "production")
    return sanitize(env)


def target_environment_id(target: Target | None, fallback: str = "production") -> str:
    """Return a stable canonical environment identifier for storage and comparisons."""
    if target is None:
        return sanitize((fallback or "production").strip().lower())
    env = (target.environment or "").strip()
    name = (target.environment_name or "").strip()
    if env and (env.lower() != "production" or not name):
        return sanitize(env.lower())
    return sanitize((name or env or fallback or "production").lower())


def recorded_repair_environment(
    job: dict,
    prior: dict | None = None,
    target: Target | None = None,
) -> tuple[str | None, str]:
    """Return (environment_id, display_label) bound to recorded repair evidence only."""
    ctx_target = (job.get("context") or {}).get("target")
    ctx_target = ctx_target if isinstance(ctx_target, dict) else {}
    prior_dict = prior if isinstance(prior, dict) else {}
    pre_deploy = _pre_deploy_from_job(job) or {}
    raw_candidates = (
        prior_dict.get("environment_id"),
        ctx_target.get("environment_id"),
        None if "environment_id" in prior_dict else prior_dict.get("environment"),
        ctx_target.get("environment"),
        pre_deploy.get("environment"),
        pre_deploy.get("deployment_target"),
    )
    raw_id = next(
        (v for v in raw_candidates if isinstance(v, str) and v.strip() and v.strip().lower() != "unknown"),
        None,
    )
    if raw_id is not None:
        env_id = sanitize(raw_id.strip().lower())
    else:
        return None, "unknown"

    raw_label = prior_dict.get("environment") or ctx_target.get("environment")
    if isinstance(raw_label, str) and raw_label.strip():
        env_label = sanitize(raw_label.strip())
    elif target is not None and target_environment_id(target) == env_id:
        env_label = target_environment(target)
    else:
        env_label = sanitize(env_id if len(env_id) < 30 else "production")
    return env_id, env_label


def _short_sha(sha: str | None) -> str:
    return sha[:8] if sha else ""


def _revision_label(revision: dict | None) -> str:
    if not revision:
        return "unknown revision"
    parts = [p for p in (revision.get("deployment_id"), _short_sha(revision.get("commit_sha"))) if p]
    if len(parts) == 2:
        return f"{parts[0]} ({parts[1]})"
    return parts[0] if parts else "unknown revision"


def extract_revision(check: dict | None) -> dict | None:
    """Keep only sanitized deployment identifiers from a check row."""
    if not isinstance(check, dict):
        return None
    evidence = check.get("evidence")
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            evidence = {}
    if not isinstance(evidence, dict):
        evidence = {}
    deployment_id = evidence.get("deployment_id") or evidence.get("id")
    if deployment_id is not None:
        deployment_id = str(deployment_id).strip() or None
    commit_sha = valid_sha(evidence.get("commit_sha"))
    state = str(evidence.get("status") or evidence.get("state") or "").strip()
    if not deployment_id and not commit_sha and state in {"", "NO_DEPLOYMENTS"}:
        return None
    raw_healthy = check.get("healthy")
    healthy = None if raw_healthy is None else bool(raw_healthy)
    result = {
        "deployment_id": deployment_id,
        "commit_sha": commit_sha,
        "repository": _valid_repo(evidence.get("repository")),
        "branch": sanitize(str(evidence["branch"])) if isinstance(evidence.get("branch"), str) else None,
        "state": state or None,
        "healthy": healthy,
        "deployed_at": _positive_time(evidence.get("deployed_at")),
        "checked": _positive_time(check.get("checked")),
        "rollback": bool(evidence.get("rollback")),
    }
    if isinstance(evidence.get("environment"), str) and evidence["environment"].strip():
        result["environment"] = sanitize(evidence["environment"].strip())
    if isinstance(evidence.get("rollback_to"), str) and evidence["rollback_to"].strip():
        result["rollback_to"] = sanitize(evidence["rollback_to"].strip())
    if isinstance(evidence.get("deployment_target"), str) and evidence["deployment_target"].strip():
        result["deployment_target"] = sanitize(evidence["deployment_target"].strip())
    return sanitize(result)


def _deployment_environment_matches(target: Target, revision: dict | None) -> bool:
    """Reject provider deployments explicitly attributed to another environment."""
    if not isinstance(revision, dict):
        return True
    allowed = {target_environment_id(target)}
    name = (target.environment_name or "").strip().lower()
    if name:
        allowed.add(name)
    env = (target.environment or "").strip().lower()
    # Exclude the default "production" alias when environment_name explicitly overrides it.
    if env and (env != "production" or not name):
        allowed.add(env)
    for field in ("deployment_target", "environment"):
        explicit = revision.get(field)
        if isinstance(explicit, str) and explicit.strip() and explicit.strip().lower() not in allowed:
            return False
    return True


def _merge_rank(job: dict, *, fallback_id: int = 0) -> tuple[float, int]:
    """Order merged repairs by effective merge time, breaking ties by numeric job ID."""
    merged_at = _positive_time(job.get("merged_at")) or _positive_time(job.get("updated")) or 0.0
    job_num = _repair_num_from_ref(job.get("id")) or fallback_id
    return (merged_at, job_num)


def _compact_revision(revision: dict | None) -> dict | None:
    if not isinstance(revision, dict):
        return None
    fields = (
        "deployment_id",
        "commit_sha",
        "repository",
        "branch",
        "state",
        "deployed_at",
        "matched_at",
        "verify_since",
        "observed_at",
        "source",
        "repair_ref",
        "incident_ref",
        "rollback",
    )
    compact = {key: revision[key] for key in fields if revision.get(key) is not None}
    return sanitize(compact) if compact else None


def _pre_deploy_from_job(job: dict) -> dict | None:
    context = job.get("context") or {}
    for check in context.get("checks", []):
        if isinstance(check, dict) and check.get("key") == "deployment":
            return extract_revision(check)
    return None


def _is_post_deploy_failure(
    incident: dict,
    matched: dict | None,
    threshold: float,
    *,
    pre_deploy: dict | None = None,
    observed: dict | None = None,
) -> bool:
    """Ignore delayed pre-deployment logs when checking for post-deploy failures."""
    ev = incident.get("evidence") or {}
    dep_id = str(ev["deployment_id"]) if ev.get("deployment_id") else None
    matched_id = str(matched["deployment_id"]) if matched and matched.get("deployment_id") else None
    observed_id = str(observed["deployment_id"]) if observed and observed.get("deployment_id") else None
    pre_id = str(pre_deploy["deployment_id"]) if pre_deploy and pre_deploy.get("deployment_id") else None
    if dep_id:
        allowed_ids = {cid for cid in (matched_id, observed_id) if cid}
        if pre_id and dep_id == pre_id and dep_id not in allowed_ids:
            return False
        if allowed_ids and dep_id not in allowed_ids:
            return False
    timestamp = _positive_time(ev.get("timestamp"))
    if timestamp is not None and not ev.get("timestamp_estimated") and timestamp < threshold:
        return False
    updated = _positive_time(incident.get("updated")) or 0
    return updated >= threshold


def _required_coverage_keys(target: Target) -> list[str]:
    keys = ["collector", "processing"]
    if target.kind == "railway" and target.logs:
        keys.extend(("runtime-logs", "http-logs"))
    elif target.kind == "vercel" and target.logs:
        keys.append("runtime-logs")
    return keys


def _evaluate_probes(
    target: Target,
    incident: dict,
    checks: dict[str, dict],
    post_deploy_since: float,
    now: float,
) -> tuple[str, str]:
    if not (applicable(target, "http") and target.url):
        return "not_applicable", "No HTTP health probe is configured for this target."
    probe_keys = ["http", "http-probe"]
    if incident.get("key") == "http-latency":
        probe_keys.append("http-latency")
    failed, challenged, pending = [], [], []
    for key in probe_keys:
        row = checks.get(key)
        if not row:
            if key == "http-probe":
                continue
            pending.append(key)
            continue
        checked = _positive_time(row.get("checked")) or 0
        fresh = recent_sample(checked, now, target.interval_seconds) and checked >= post_deploy_since
        ev = row.get("evidence") or {}
        healthy = row.get("healthy")
        if not fresh:
            pending.append(key)
            continue
        if ev.get("mitigation") == "challenge":
            challenged.append(key)
        elif healthy == 0:
            failed.append(f"{key} (HTTP {ev['http_status']})" if ev.get("http_status") else key)
        elif healthy is None:
            pending.append(key)
    if failed:
        return "failed", f"Post-deployment probe failed: {', '.join(failed)}."
    if challenged:
        return "challenged", "Security challenge prevented post-deployment health probe verification."
    if pending:
        return "pending", f"Waiting for fresh post-deployment probes ({', '.join(pending)})."
    return "passed", "Fresh post-deployment health probes passed."


def _evaluate_coverage(
    target: Target,
    incident: dict,
    checks: dict[str, dict],
    state: dict[str, Any],
    post_deploy_since: float,
    now: float,
) -> tuple[str, str]:
    if incident.get("kind") in QUIET_KINDS:
        if target.kind in {"railway", "vercel"} and not target.logs:
            return "incomplete", "Log collection is disabled for this target; event coverage is unavailable."
        source = (incident.get("evidence") or {}).get("source")
        if target.ingest_secret_env and source in {"ingest", "mixed"}:
            return (
                "incomplete",
                "Incident came from push ingestion; polled log streams cannot prove complete coverage.",
            )
    incomplete, delayed = [], []
    for key in _required_coverage_keys(target):
        row = checks.get(key)
        if not row:
            delayed.append(key)
            continue
        healthy = row.get("healthy")
        checked = _positive_time(row.get("checked")) or 0
        if healthy != 1:
            incomplete.append(key)
            continue
        if not recent_sample(checked, now, target.interval_seconds) or checked < post_deploy_since:
            delayed.append(key)
            continue
        if key in {"runtime-logs", "http-logs"}:
            checkpoint = _positive_time(state.get(f"log-poll:{target.id}:{key}"))
            if (
                checkpoint is None
                or checkpoint < post_deploy_since
                or not recent_sample(checkpoint, now, target.interval_seconds)
            ):
                delayed.append(key)
    if incomplete:
        return "incomplete", f"Partial or failing source coverage after deployment ({', '.join(incomplete)})."
    if delayed:
        return "delayed", f"Delayed source coverage — waiting for fresh post-deployment {', '.join(delayed)}."
    return "complete", "Fresh, complete source coverage confirmed for this environment."


def _select_working_revision(
    working_rows: list[dict],
    *,
    exclude_deployment_id: str | None = None,
    exclude_commit_sha: str | None = None,
) -> dict | None:
    for row in working_rows:
        if exclude_deployment_id and row.get("deployment_id") == exclude_deployment_id:
            continue
        if exclude_commit_sha and row.get("commit_sha") and row.get("commit_sha") == exclude_commit_sha:
            continue
        return _compact_revision(row)
    return None


def _target_is_working(
    target: Target,
    checks: dict[str, dict],
    state: dict[str, Any],
    open_non_monitoring: int,
    now: float,
    *,
    first_seen: float | None = None,
) -> dict | None:
    """Return the active deployment revision if every check in this environment is fresh and healthy."""
    if not applicable(target, "deployment") or open_non_monitoring > 0:
        return None
    if monitor_status(state.get("heartbeat"), now) != "running":
        return None
    dep_row = checks.get("deployment")
    if not dep_row or dep_row.get("healthy") != 1:
        return None
    dep_checked = _positive_time(dep_row.get("checked")) or 0
    if not recent_sample(dep_checked, now, target.interval_seconds):
        return None
    revision = extract_revision(dep_row)
    if not revision or not revision.get("deployment_id"):
        return None
    if revision.get("rollback") or not _deployment_environment_matches(target, revision):
        return None
    since = (
        _positive_time(revision.get("deployed_at"))
        or _positive_time(first_seen)
        or _positive_time(revision.get("checked"))
        or now
    )
    probe_status, _ = _evaluate_probes(target, {"kind": "availability", "key": "http"}, checks, since, now)
    if probe_status not in {"passed", "not_applicable"}:
        return None
    coverage_status, _ = _evaluate_coverage(
        target, {"kind": "availability", "key": "http"}, checks, state, since, now
    )
    if coverage_status != "complete":
        return None
    return revision


def _evaluate_deployment(
    job: dict,
    target: Target | None,
    environment: str,
    expected_commits: set[str],
    expected_repo: str | None,
    merged_at: float,
    pre_deploy: dict | None,
    observed: dict | None,
    matched: dict | None,
    verified_at: float | None,
    rolled_back_at: float | None,
    rollback_revision: dict | None,
    now: float,
) -> tuple[str, str, dict | None, float | None, dict | None, dict | None]:
    superseded_by = None
    if target is None or not applicable(target, "deployment"):
        provider = target.kind.capitalize() if target else "This"
        return (
            "unknown",
            f"{provider} target does not supply a provider deployment revision link.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )
    if not expected_commits:
        return (
            "unknown",
            "Merged repair lacks a verified commit SHA to match against provider deployments.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )
    if observed is None:
        if matched:
            return (
                "unknown",
                "Provider deployment check is missing; cannot confirm whether the fix is still active.",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        return (
            "awaiting_deployment",
            f"Awaiting deployment in {environment} — no provider deployment recorded yet.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )
    obs_id = observed.get("deployment_id")
    obs_sha = observed.get("commit_sha")
    obs_repo = (observed.get("repository") or "").lower() or None
    obs_healthy = observed.get("healthy")
    obs_rollback = bool(observed.get("rollback"))
    obs_explicit_deployed_at = _positive_time(observed.get("deployed_at"))
    obs_checked = _positive_time(observed.get("checked"))
    obs_deployed_at = obs_explicit_deployed_at or obs_checked or 0
    wrong_repo = bool(expected_repo and obs_repo and obs_repo != expected_repo)
    wrong_target = not _deployment_environment_matches(target, observed)
    pre_merge_rollout = bool(
        merged_at
        and (
            (obs_explicit_deployed_at is not None and obs_explicit_deployed_at < merged_at)
            or (obs_checked is not None and obs_checked < merged_at)
            or (obs_explicit_deployed_at is None and obs_checked is None)
        )
    )
    sha_matches = bool(
        obs_sha
        and obs_sha in expected_commits
        and not wrong_repo
        and not wrong_target
        and not pre_merge_rollout
    )

    # Handle in-scope explicit rollback signals before any SHA or deployment-ID confirmation path.
    if obs_rollback and not wrong_repo and not wrong_target:
        if matched or sha_matches:
            rolled_back_at = rolled_back_at or now
            rollback_revision = observed
            origin = _revision_label(matched) if matched else _revision_label(observed)
            return (
                "rolled_back",
                f"Deployment {origin} was rolled back to {_revision_label(observed)}.",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        return (
            "unrelated_deployment",
            f"Awaiting deployment — latest rollout {_revision_label(observed)} is a rollback, not the "
            "merged repair.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )

    if sha_matches:
        if obs_healthy is True:
            if not matched or matched.get("deployment_id") != obs_id or rolled_back_at:
                reactivated = bool(rolled_back_at)
                if reactivated:
                    # Reactivating after a rollback cannot reuse pre-rollback probes or recovery.
                    boundary = max(
                        merged_at,
                        rolled_back_at,
                        obs_checked or now,
                        now,
                    )
                    matched = {
                        **observed,
                        "deployed_at": max(merged_at, obs_deployed_at or now),
                        "matched_at": boundary,
                        "verify_since": boundary,
                    }
                else:
                    matched = {
                        **observed,
                        "deployed_at": max(merged_at, obs_deployed_at or now),
                        "matched_at": now,
                    }
                rolled_back_at = None
                rollback_revision = None
            else:
                matched = {**matched, "checked": observed.get("checked") or matched.get("checked")}
            return (
                "confirmed",
                f"Provider deployment {_revision_label(matched)} confirmed in {environment}.",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        if obs_healthy is False:
            return (
                "deployment_failed",
                f"Deployment {_revision_label(observed)} for the merged repair failed "
                f"({observed.get('state') or 'error'}).",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        return (
            "awaiting_deployment",
            f"Deployment {_revision_label(observed)} for the merged repair is "
            f"{observed.get('state') or 'in progress'}.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )

    # Provider returned a deployment without a commit SHA.
    if obs_sha is None and not wrong_repo and not wrong_target and obs_healthy is True:
        if matched:
            same_as_matched = bool(obs_id and obs_id == matched.get("deployment_id"))
            if same_as_matched and not rolled_back_at:
                return (
                    "confirmed",
                    f"Provider deployment {_revision_label(matched)} confirmed in {environment}.",
                    matched,
                    rolled_back_at,
                    rollback_revision,
                    superseded_by,
                )
            reverted_to_pre = bool(pre_deploy and obs_id and obs_id == pre_deploy.get("deployment_id"))
            if reverted_to_pre or rolled_back_at:
                rolled_back_at = rolled_back_at or now
                rollback_revision = observed
                return (
                    "rolled_back",
                    f"Matched deployment {_revision_label(matched)} was rolled back to "
                    f"{_revision_label(observed)}.",
                    matched,
                    rolled_back_at,
                    rollback_revision,
                    superseded_by,
                )
            return (
                "unknown",
                f"Active deployment {_revision_label(observed)} has no commit link; cannot verify whether "
                "the repair is still running.",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        return (
            "unknown",
            f"Provider deployment {_revision_label(observed)} has no reliable commit link; cannot confirm "
            "whether the merged repair is deployed.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )

    # Non-matching deployment with a known SHA, wrong repo, wrong target, or pre-merge rollout.
    if matched:
        base_sha = valid_sha(job.get("base_sha"))
        in_scope = not wrong_repo and not wrong_target
        is_rollback = bool(
            rolled_back_at
            or (
                in_scope
                and (
                    (pre_deploy and obs_id and obs_id == pre_deploy.get("deployment_id"))
                    or (pre_deploy and obs_sha and obs_sha == pre_deploy.get("commit_sha"))
                    or (base_sha and obs_sha and obs_sha == base_sha)
                    or (
                        obs_deployed_at
                        and matched.get("deployed_at")
                        and obs_deployed_at < matched["deployed_at"]
                    )
                )
            )
        )
        if is_rollback:
            rolled_back_at = rolled_back_at or now
            rollback_revision = rollback_revision or observed
            return (
                "rolled_back",
                f"Matched deployment {_revision_label(matched)} was rolled back to "
                f"{_revision_label(rollback_revision)}.",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        if obs_healthy is False and not wrong_repo and not wrong_target:
            return (
                "deployment_failed",
                f"Newer deployment {_revision_label(observed)} after {_revision_label(matched)} failed "
                f"({observed.get('state') or 'error'}).",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        if verified_at and obs_healthy is True and not wrong_repo and not wrong_target:
            superseded_by = observed
            return (
                "confirmed",
                f"Verified on {_revision_label(matched)}; newer deployment "
                f"{_revision_label(observed)} is now active.",
                matched,
                rolled_back_at,
                rollback_revision,
                superseded_by,
            )
        return (
            "superseded",
            f"Matched deployment {_revision_label(matched)} was replaced by "
            f"{_revision_label(observed)} without a confirmed healthy in-scope successor.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )

    # Never matched yet: distinguish no rollout vs unrelated deployment.
    same_as_pre = bool(pre_deploy and obs_id and obs_id == pre_deploy.get("deployment_id"))
    if (
        same_as_pre
        or pre_merge_rollout
        or (not wrong_repo and not wrong_target and obs_deployed_at and obs_deployed_at <= merged_at)
    ):
        return (
            "awaiting_deployment",
            f"Awaiting deployment — {environment} is still serving pre-merge revision "
            f"{_revision_label(observed)}.",
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        )
    if wrong_repo:
        reason = (
            f"Awaiting deployment — latest rollout {_revision_label(observed)} came from unrelated "
            f"repository {observed.get('repository')}."
        )
    elif wrong_target:
        observed_env = (
            observed.get("deployment_target") or observed.get("environment") or "another environment"
        )
        reason = (
            f"Awaiting deployment — latest rollout {_revision_label(observed)} targeted "
            f"{observed_env}, not {environment}."
        )
    else:
        reason = (
            f"Awaiting deployment — latest rollout {_revision_label(observed)} deployed an unrelated "
            "commit, not the merged repair."
        )
    return (
        "unrelated_deployment",
        reason,
        matched,
        rolled_back_at,
        rollback_revision,
        superseded_by,
    )


def evaluate_verification(
    job: dict,
    incident: dict,
    target: Target | None,
    checks: dict[str, dict],
    state: dict[str, Any],
    newer_incidents: list[dict],
    working_rows: list[dict],
    prior: dict | None,
    now: float,
    *,
    incident_archived: bool = False,
) -> dict:
    """Compute the durable post-merge verification record for one merged repair."""
    prior = prior if isinstance(prior, dict) else {}
    environment_id, environment = recorded_repair_environment(job, prior, target)
    missing_recorded_env = environment_id is None
    target_env_mismatch = bool(
        missing_recorded_env or (target is not None and target_environment_id(target) != environment_id)
    )
    effective_target = None if target_env_mismatch else target
    reviewed_commit = valid_sha(job.get("commit_sha"))
    merge_commit = valid_sha(job.get("merge_commit_sha"))
    merged_head = valid_sha(job.get("merged_head_sha"))
    merged_at = _positive_time(job.get("merged_at")) or _positive_time(job.get("updated")) or now
    extra_after_review = bool(reviewed_commit and merged_head and merged_head != reviewed_commit)
    reviewed_merged_unchanged = bool(reviewed_commit and merged_head and merged_head == reviewed_commit)
    expected_commits = (
        {merge_commit} if merge_commit else ({reviewed_commit} if reviewed_merged_unchanged else set())
    )
    expected_repo = job["destination"][0].lower() if job.get("destination") else None
    pre_deploy = prior.get("pre_deploy_revision") or _pre_deploy_from_job(job)
    observed = (
        extract_revision(checks.get("deployment"))
        if effective_target and applicable(effective_target, "deployment")
        else None
    )
    matched = prior.get("matched_deployment")
    verified_at = _positive_time(prior.get("verified_at"))
    verified_revision = prior.get("verified_revision")
    rolled_back_at = _positive_time(prior.get("rolled_back_at"))
    rollback_revision = prior.get("rollback_revision")
    prior_recurrence = prior.get("recurrence") if isinstance(prior.get("recurrence"), dict) else None

    prior_rolled_back = bool(rolled_back_at)
    live = monitor_status(state.get("heartbeat"), now) == "running"
    if missing_recorded_env:
        deployment_status = "unknown"
        deployment_reason = (
            f"Repair {job['id']} has no recorded environment metadata; cannot verify it safely "
            "against live target checks."
        )
        superseded_by = None
    elif target_env_mismatch:
        deployment_status = "unknown"
        deployment_reason = (
            f"Target {target.id} is configured for {target_environment(target)}, not {environment}; "
            f"cannot verify {job['id']} from a different environment."
        )
        superseded_by = None
    else:
        (
            deployment_status,
            deployment_reason,
            matched,
            rolled_back_at,
            rollback_revision,
            superseded_by,
        ) = _evaluate_deployment(
            job,
            effective_target,
            environment,
            expected_commits,
            expected_repo,
            merged_at,
            pre_deploy,
            observed,
            matched,
            verified_at,
            rolled_back_at,
            rollback_revision,
            now,
        )
    if prior_rolled_back and rolled_back_at is None and deployment_status == "confirmed":
        # A fresh matching deployment after a rollback must re-verify from scratch.
        verified_at = None
        verified_revision = None

    deploy_boundary = max(
        merged_at,
        _positive_time((matched or {}).get("deployed_at"))
        or _positive_time((matched or {}).get("matched_at"))
        or merged_at,
    )
    post_deploy_since = max(
        deploy_boundary,
        _positive_time((matched or {}).get("verify_since")) or deploy_boundary,
    )
    health_check_since = post_deploy_since
    if superseded_by:
        prior_obs = (
            prior.get("observed_deployment") if isinstance(prior.get("observed_deployment"), dict) else None
        )
        if _positive_time(superseded_by.get("deployed_at")):
            successor_since = _positive_time(superseded_by.get("deployed_at"))
        elif (
            prior_obs
            and prior_obs.get("deployment_id") == superseded_by.get("deployment_id")
            and _positive_time(prior_obs.get("observed_at") or prior_obs.get("deployed_at"))
        ):
            successor_since = _positive_time(prior_obs.get("observed_at") or prior_obs.get("deployed_at"))
        else:
            successor_since = _positive_time(superseded_by.get("checked")) or now
        superseded_by = {**superseded_by, "observed_at": successor_since}
        if observed and observed.get("deployment_id") == superseded_by.get("deployment_id"):
            observed = {**observed, "observed_at": successor_since}
        health_check_since = max(post_deploy_since, successor_since)

    dep_check = checks.get("deployment") if effective_target else None
    dep_fresh = bool(
        live
        and effective_target
        and dep_check
        and recent_sample(dep_check.get("checked"), now, effective_target.interval_seconds)
    )

    probe_status, probe_summary = "pending", "Waiting for matching deployment before checking probes."
    coverage_status, coverage_summary = "pending", "Waiting for matching deployment before checking coverage."
    if deployment_status == "confirmed" and effective_target is not None:
        if not live:
            probe_status, probe_summary = "stale", "Monitor is stopped or stale; probes cannot be verified."
            coverage_status, coverage_summary = (
                "stale",
                "Monitor is stopped or stale; source coverage cannot be verified.",
            )
        else:
            probe_status, probe_summary = _evaluate_probes(
                effective_target, incident, checks, health_check_since, now
            )
            coverage_status, coverage_summary = _evaluate_coverage(
                effective_target, incident, checks, state, health_check_since, now
            )

    # Check whether the same failure returned after deployment, recovery, or merge.
    recurrence = dict(prior_recurrence) if prior_recurrence else None
    recurred_incident = None
    failure_cutoff = (
        max(post_deploy_since, verified_at)
        if (matched and verified_at)
        else (post_deploy_since if matched else merged_at)
    )
    for candidate in [] if target_env_mismatch else newer_incidents:
        if candidate["id"] <= incident["id"]:
            continue
        if (candidate.get("opened") or 0) < failure_cutoff:
            continue
        if not _is_post_deploy_failure(
            candidate,
            matched,
            failure_cutoff,
            pre_deploy=pre_deploy,
            observed=observed if matched else None,
        ):
            continue
        if candidate.get("status") == "open" or (
            recurrence and recurrence.get("incident_ref") == candidate["ref"]
        ):
            recurred_incident = candidate
            break
    if (
        recurred_incident is None
        and not target_env_mismatch
        and deployment_status == "confirmed"
        and matched
        and incident.get("status") == "open"
        and incident.get("kind") in QUIET_KINDS
        and _is_post_deploy_failure(
            incident, matched, failure_cutoff, pre_deploy=pre_deploy, observed=observed
        )
    ):
        recurred_incident = incident

    if recurred_incident is not None:
        same_recurrence = bool(recurrence and recurrence.get("incident_ref") == recurred_incident["ref"])
        inc_dep_id = (recurred_incident.get("evidence") or {}).get("deployment_id")
        inc_dep_str = str(inc_dep_id).strip() if inc_dep_id else None
        existing_failing = recurrence.get("failing_revision") if same_recurrence else None

        def _revision_for_incident_id(dep_id_str: str) -> dict | None:
            for candidate_rev in (matched, observed, verified_revision, *working_rows):
                if (
                    isinstance(candidate_rev, dict)
                    and str(candidate_rev.get("deployment_id") or "") == dep_id_str
                ):
                    return _compact_revision(candidate_rev)
            return _compact_revision({"deployment_id": dep_id_str})

        if inc_dep_str:
            if (
                same_recurrence
                and existing_failing
                and str(existing_failing.get("deployment_id") or "") == inc_dep_str
            ):
                failing_revision = dict(existing_failing)
            else:
                failing_revision = _revision_for_incident_id(inc_dep_str)
        elif same_recurrence and existing_failing:
            failing_revision = dict(existing_failing)
        else:
            failing_revision = _compact_revision(observed or matched)
        working_candidates = list(working_rows)
        if verified_revision and verified_revision.get("deployment_id"):
            working_candidates.append(
                {
                    **verified_revision,
                    "observed_at": verified_at or now,
                    "source": "verified_recovery",
                    "repair_ref": job["id"],
                    "incident_ref": incident["ref"],
                }
            )
        working_candidates.sort(
            key=lambda row: (
                _positive_time(row.get("observed_at")) or 0.0,
                1 if row.get("source") == "verified_recovery" else 0,
            ),
            reverse=True,
        )
        last_working = (
            recurrence.get("last_known_working_revision")
            if same_recurrence and recurrence.get("last_known_working_revision")
            else _select_working_revision(
                working_candidates,
                exclude_deployment_id=(failing_revision or {}).get("deployment_id"),
                exclude_commit_sha=(failing_revision or {}).get("commit_sha"),
            )
        )
        recurrence = {
            "incident_ref": recurred_incident["ref"],
            "prior_incident_ref": incident["ref"],
            "prior_repair_ref": job["id"],
            "detected_at": recurrence["detected_at"] if same_recurrence else now,
            "after_verified_recovery": bool(
                recurrence.get("after_verified_recovery")
                if same_recurrence
                else (verified_at and (recurred_incident.get("opened") or now) >= verified_at)
            ),
            "auto_repair_paused": recurrence.get("auto_repair_paused", True) if same_recurrence else True,
            "alerted_at": recurrence.get("alerted_at") if same_recurrence else None,
            "failing_revision": _compact_revision(failing_revision),
            "last_known_working_revision": _compact_revision(last_working),
        }

    manual_verification_required = False
    manual_reason = None
    if recurrence is not None:
        status = "recurred"
        pause_note = (
            " Automatic repairs are paused while you review."
            if recurrence.get("auto_repair_paused", True)
            else " Automatic repair pause cleared after review."
        )
        if recurrence["after_verified_recovery"]:
            summary = (
                f"Failure recurred as {recurrence['incident_ref']} after verified recovery from "
                f"{job['id']}.{pause_note}"
            )
        else:
            summary = (
                f"Same failure returned ({recurrence['incident_ref']}) after repair {job['id']}.{pause_note}"
            )
    elif deployment_status == "rolled_back":
        status = "rolled_back"
        summary = deployment_reason
    elif deployment_status in {"unknown", "superseded"}:
        status = "unknown"
        manual_verification_required = True
        manual_reason = deployment_reason
        summary = deployment_reason
    elif deployment_status == "deployment_failed":
        status = "probe_failed"
        summary = deployment_reason
    elif deployment_status in {"awaiting_deployment", "unrelated_deployment"}:
        status = "awaiting_deployment"
        summary = deployment_reason
    elif not live:
        status = "monitor_stopped"
        summary = "Monitor is stopped or stale. Fresh probes and source coverage are required to verify."
    elif not dep_fresh:
        status = "awaiting_verification"
        summary = "Deployment check is stale. Waiting for a fresh provider reading."
    elif probe_status in {"failed", "challenged"}:
        status = "probe_failed"
        summary = probe_summary
    elif coverage_status == "incomplete":
        status = "coverage_incomplete"
        summary = coverage_summary
    elif probe_status == "pending":
        status = "awaiting_verification"
        summary = probe_summary
    elif coverage_status == "delayed":
        status = "coverage_incomplete"
        summary = coverage_summary
    else:
        direct_check = checks.get(incident["key"])
        direct_checked = _positive_time((direct_check or {}).get("checked")) or 0
        direct_fresh = bool(
            direct_check is not None
            and recent_sample(direct_checked, now, target.interval_seconds)
            and direct_checked >= health_check_since
        )
        direct_healthy = bool(direct_fresh and direct_check.get("healthy") == 1)
        direct_failed = bool(direct_fresh and direct_check.get("healthy") == 0)
        recovery_evidence = (incident.get("evidence") or {}).get("recovery") or {}
        resolved_at = (
            _positive_time(incident.get("updated"))
            if incident.get("status") == "resolved" and not incident_archived
            else None
        )
        # A job's initial evidence predates the recovery. Once the original
        # incident expires, only this deployment's own saved proof can replace it.
        saved_recovery = (
            incident_archived
            and verified_at is not None
            and post_deploy_since <= verified_at <= now
            and prior.get("repair_ref") == job["id"]
            and prior.get("incident_ref") == incident["ref"]
            and prior.get("condition_key") == incident["key"]
            and prior.get("target") == incident["target"]
            and valid_sha((verified_revision or {}).get("commit_sha")) in expected_commits
            and (verified_revision or {}).get("deployment_id") == (matched or {}).get("deployment_id")
        )
        probe_verified = bool(
            incident.get("kind") not in QUIET_KINDS
            and probe_status == "passed"
            and direct_healthy
            and (saved_recovery or (resolved_at is not None and resolved_at >= deploy_boundary))
            and not recovery_evidence.get("quiet_seconds")
            and recovery_evidence.get("sample_status") != "no_recent_sample"
        )
        if direct_failed and incident.get("kind") not in QUIET_KINDS:
            status = "probe_failed"
            summary = f"Post-deployment check failed for {incident['key']}."
        elif verified_at and superseded_by and probe_status == "passed" and direct_healthy:
            status = "verified"
            summary = (
                f"Verified recovery on {_revision_label(verified_revision)}. "
                f"Newer deployment {_revision_label(superseded_by)} is healthy."
            )
        elif probe_verified:
            status = "verified"
            verified_at = verified_at or now
            verified_revision = verified_revision or _compact_revision(matched)
            summary = (
                f"Verified recovery in {environment}: {_revision_label(matched)} passed fresh probes "
                "with complete source coverage."
            )
        elif (
            direct_healthy
            and incident.get("kind") not in QUIET_KINDS
            and (incident_archived or (resolved_at is not None and resolved_at < deploy_boundary))
        ):
            status = "manual_verification_required"
            manual_verification_required = True
            reason = (
                "The original recovery record has expired."
                if incident_archived
                else "The incident recovered before deployment."
            )
            manual_reason = f"{reason} Verify the failing operation on the active deployment."
            summary = manual_reason
        elif incident.get("kind") in QUIET_KINDS or probe_status == "not_applicable":
            status = "manual_verification_required"
            manual_verification_required = True
            manual_reason = (
                "A quiet log stream alone cannot confirm the fix. Exercise the failing operation in "
                f"{environment} to verify recovery."
                if incident.get("kind") in QUIET_KINDS
                else "No live probe directly exercises the failing operation. Verify recovery manually."
            )
            summary = (
                f"Deployment {_revision_label(matched)} is live with fresh checks and complete coverage, "
                "but the failing operation still needs manual verification."
            )
        else:
            status = "awaiting_verification"
            summary = (
                f"Deployment {_revision_label(matched)} is live; waiting for repeated probe recovery "
                "confirmation."
            )

    last_working = (
        recurrence.get("last_known_working_revision")
        if recurrence
        else _select_working_revision(
            working_rows,
            exclude_deployment_id=(observed or {}).get("deployment_id")
            if status in {"probe_failed", "rolled_back", "recurred"}
            else None,
            exclude_commit_sha=(observed or {}).get("commit_sha")
            if status in {"probe_failed", "rolled_back", "recurred"}
            else None,
        )
    )

    record = {
        "target": incident["target"],
        "environment": environment,
        "environment_id": environment_id,
        "incident_ref": incident["ref"],
        "repair_ref": job["id"],
        "condition_key": incident["key"],
        "incident_kind": incident["kind"],
        "repository": (job.get("destination") or [job.get("repository")])[0],
        "base_branch": (job.get("destination") or [None, None])[1],
        "reviewed_commit": reviewed_commit,
        "merge_commit": merge_commit,
        "merged_at": merged_at,
        "extra_commits_after_review": extra_after_review,
        "pr_url": job.get("pr_url"),
        "status": status,
        "label": STATUS_LABELS.get(status, "Unverified"),
        "summary": summary,
        "deployment_status": deployment_status,
        "deployment_reason": deployment_reason,
        "probe_status": probe_status,
        "probe_summary": probe_summary,
        "coverage_status": coverage_status,
        "coverage_summary": coverage_summary,
        "manual_verification_required": manual_verification_required,
        "manual_verification_reason": manual_reason,
        "pre_deploy_revision": _compact_revision(pre_deploy),
        "observed_deployment": _compact_revision(observed),
        "matched_deployment": _compact_revision(matched),
        "verified_at": verified_at,
        "verified_revision": _compact_revision(verified_revision),
        "rolled_back_at": rolled_back_at,
        "rollback_revision": _compact_revision(rollback_revision),
        "last_known_working_revision": _compact_revision(last_working),
        "recurrence": recurrence,
    }
    # Sanitize every value individually without letting sanitize()'s 30-key cap drop fields.
    return {key: sanitize(value) for key, value in record.items()}


def _patch_step(job: dict | None) -> dict:
    if not job:
        return {
            "key": "patch",
            "title": "Checked patch",
            "status": "pending",
            "label": "Not started",
            "detail": "No code repair has been prepared for this incident.",
            "at": None,
            "identifiers": {},
        }
    check_count = len(job["checks"]) if isinstance(job.get("checks"), list) else job.get("check_count")
    reviews = job.get("reviews") if isinstance(job.get("reviews"), list) else []
    latest_round = job.get("review_round") or (max((r.get("round", 0) for r in reviews), default=0) or None)
    latest_reviews = [r for r in reviews if not latest_round or r.get("round") == latest_round]
    reviewed_commit = valid_sha(job.get("commit_sha"))
    identifiers = {"repair_ref": job["id"]}
    if reviewed_commit:
        identifiers["reviewed_commit"] = reviewed_commit
    if check_count:
        identifiers["checks_passed"] = check_count
    if job["status"] in {"pr_open", "merged", "closed"}:
        parts = []
        if check_count:
            parts.append(f"{check_count} required {'check' if check_count == 1 else 'checks'} passed")
        if latest_reviews and all(r.get("verdict") == "pass" for r in latest_reviews):
            parts.append(f"{len(latest_reviews)} independent code reviews passed")
        if reviewed_commit:
            parts.append(f"reviewed commit {reviewed_commit[:8]}")
        return {
            "key": "patch",
            "title": "Checked patch",
            "status": "passed",
            "label": "Validated & reviewed" if latest_reviews else "Validated",
            "detail": " · ".join(parts) or f"Prepared repair {job['id']}.",
            "at": _positive_time(job.get("updated")),
            "identifiers": identifiers,
        }
    if job["status"] in {"blocked", "interrupted", "cancelled"}:
        return {
            "key": "patch",
            "title": "Checked patch",
            "status": "failed" if job["status"] == "blocked" else "warning",
            "label": job["status"].replace("_", " ").capitalize(),
            "detail": job.get("error") or job.get("summary") or f"Repair {job['id']} did not finish.",
            "at": _positive_time(job.get("updated")),
            "identifiers": identifiers,
        }
    return {
        "key": "patch",
        "title": "Checked patch",
        "status": "pending",
        "label": job["status"].replace("_", " ").capitalize(),
        "detail": job.get("summary") or f"Repair {job['id']} is running locally.",
        "at": _positive_time(job.get("updated")),
        "identifiers": identifiers,
    }


def _pr_step(job: dict | None, record: dict | None) -> dict:
    if not job or not job.get("pr_url"):
        return {
            "key": "pr",
            "title": "Merged PR",
            "status": "pending",
            "label": "Not opened",
            "detail": "No pull request has been opened yet.",
            "at": None,
            "identifiers": {},
        }
    merge_commit = valid_sha((record or {}).get("merge_commit") or job.get("merge_commit_sha"))
    identifiers = {"pr_url": job["pr_url"]}
    if merge_commit:
        identifiers["merge_commit"] = merge_commit
    if job["status"] == "merged":
        detail = f"Merged pull request ({merge_commit[:8]})." if merge_commit else "Pull request merged."
        if (record or {}).get("extra_commits_after_review"):
            detail += " Additional commits were merged after OpsWatch's reviewed commit."
        return {
            "key": "pr",
            "title": "Merged PR",
            "status": "passed",
            "label": "Merged",
            "detail": detail,
            "at": _positive_time(
                (record or {}).get("merged_at") or job.get("merged_at") or job.get("updated")
            ),
            "identifiers": identifiers,
        }
    if job["status"] == "pr_open":
        return {
            "key": "pr",
            "title": "Merged PR",
            "status": "pending",
            "label": "Draft PR open",
            "detail": "Waiting for owner review and merge. OpsWatch never merges automatically.",
            "at": _positive_time(job.get("updated")),
            "identifiers": identifiers,
        }
    return {
        "key": "pr",
        "title": "Merged PR",
        "status": "warning",
        "label": "Closed unmerged",
        "detail": "The pull request closed without merging.",
        "at": _positive_time(job.get("updated")),
        "identifiers": identifiers,
    }


def _deployment_step(record: dict | None) -> dict:
    if not record:
        return {
            "key": "deployment",
            "title": "Deployment",
            "status": "pending",
            "label": "Not merged",
            "detail": "Deployment tracking starts once the pull request is merged.",
            "at": None,
            "identifiers": {},
        }
    dep_status = record.get("deployment_status")
    revision = record.get("matched_deployment") or record.get("observed_deployment")
    if dep_status == "rolled_back":
        revision = record.get("rollback_revision") or record.get("observed_deployment")
    identifiers = {}
    if revision:
        if revision.get("deployment_id"):
            identifiers["deployment_id"] = revision["deployment_id"]
        if revision.get("commit_sha"):
            identifiers["commit_sha"] = revision["commit_sha"]
        if revision.get("state"):
            identifiers["state"] = revision["state"]
    mapping = {
        "confirmed": ("passed", "Confirmed"),
        "awaiting_deployment": ("awaiting_deployment", "Awaiting deployment"),
        "unrelated_deployment": ("awaiting_deployment", "Awaiting deployment"),
        "rolled_back": ("rolled_back", "Rolled back"),
        "deployment_failed": ("failed", "Deployment failed"),
        "superseded": ("unknown", "Unknown"),
        "unknown": ("unknown", "Unknown"),
    }
    step_status, label = mapping.get(dep_status, ("unknown", "Unknown"))
    at = None
    if dep_status == "confirmed":
        at = _positive_time((record.get("matched_deployment") or {}).get("deployed_at")) or _positive_time(
            (record.get("matched_deployment") or {}).get("matched_at")
        )
    elif dep_status == "rolled_back":
        at = _positive_time(record.get("rolled_back_at"))
    elif revision:
        at = _positive_time(revision.get("deployed_at") or revision.get("checked"))
    return {
        "key": "deployment",
        "title": "Deployment",
        "status": step_status,
        "label": label,
        "detail": record.get("deployment_reason") or "Awaiting matching deployment revision.",
        "at": at,
        "identifiers": identifiers,
    }


def _verification_step(record: dict | None) -> dict:
    if not record:
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "pending",
            "label": "Pending",
            "detail": "Post-deployment probes and source coverage are checked after rollout.",
            "at": None,
            "identifiers": {},
        }
    status = record.get("status")
    identifiers = {
        "probe_status": record.get("probe_status"),
        "coverage_status": record.get("coverage_status"),
    }
    if record.get("verified_at"):
        ver_rev = record.get("verified_revision") or {}
        if ver_rev.get("deployment_id"):
            identifiers["verified_deployment_id"] = ver_rev["deployment_id"]
        if ver_rev.get("commit_sha"):
            identifiers["verified_commit_sha"] = ver_rev["commit_sha"]
    if status == "verified":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "passed",
            "label": "Verified recovery",
            "detail": record.get("summary") or "Fresh probes and source coverage confirmed recovery.",
            "at": _positive_time(record.get("verified_at")),
            "identifiers": identifiers,
        }
    if status == "recurred" and record.get("verified_at"):
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "passed",
            "label": "Previously verified",
            "detail": (
                f"Recovery was verified on {_revision_label(record.get('verified_revision'))} "
                "before the failure later returned."
            ),
            "at": _positive_time(record.get("verified_at")),
            "identifiers": identifiers,
        }
    if status == "rolled_back" and record.get("verified_at"):
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "rolled_back",
            "label": "Invalidated by rollback",
            "detail": "The verified deployment was rolled back; recovery is no longer confirmed.",
            "at": _positive_time(record.get("rolled_back_at")),
            "identifiers": identifiers,
        }
    if status == "manual_verification_required":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "manual",
            "label": "Needs manual verification",
            "detail": record.get("manual_verification_reason")
            or "A quiet log stream alone cannot confirm the fix.",
            "at": None,
            "identifiers": identifiers,
        }
    if status == "probe_failed":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "failed",
            "label": "Probe failed",
            "detail": record.get("probe_summary") or record.get("summary") or "Post-deployment probe failed.",
            "at": None,
            "identifiers": identifiers,
        }
    if status == "coverage_incomplete":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "warning",
            "label": "Incomplete coverage",
            "detail": record.get("coverage_summary") or "Logs or source coverage are incomplete or delayed.",
            "at": None,
            "identifiers": identifiers,
        }
    if status == "monitor_stopped":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "warning",
            "label": "Monitor stopped",
            "detail": "Monitor is stopped or stale; fresh probes and coverage are required.",
            "at": None,
            "identifiers": identifiers,
        }
    if status == "unknown":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "unknown",
            "label": "Unknown",
            "detail": record.get("summary") or "Provider cannot supply a reliable deployment link.",
            "at": None,
            "identifiers": identifiers,
        }
    if status == "rolled_back":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "rolled_back",
            "label": "Rolled back",
            "detail": "The deployment was rolled back before recovery could be verified.",
            "at": _positive_time(record.get("rolled_back_at")),
            "identifiers": identifiers,
        }
    if status == "awaiting_deployment":
        return {
            "key": "verification",
            "title": "Production verification",
            "status": "pending",
            "label": "Waiting for rollout",
            "detail": "Waiting for a matching deployment before verifying probes and source coverage.",
            "at": None,
            "identifiers": identifiers,
        }
    return {
        "key": "verification",
        "title": "Production verification",
        "status": "pending",
        "label": "Awaiting fresh checks",
        "detail": record.get("summary") or "Waiting for fresh post-deployment probes and source coverage.",
        "at": None,
        "identifiers": identifiers,
    }


def _recurrence_step(recurrence: dict) -> dict:
    identifiers = {
        "incident_ref": recurrence["incident_ref"],
        "prior_incident_ref": recurrence["prior_incident_ref"],
        "prior_repair_ref": recurrence["prior_repair_ref"],
    }
    if failing := recurrence.get("failing_revision"):
        if failing.get("deployment_id"):
            identifiers["failing_deployment_id"] = failing["deployment_id"]
        if failing.get("commit_sha"):
            identifiers["failing_commit_sha"] = failing["commit_sha"]
    if working := recurrence.get("last_known_working_revision"):
        if working.get("deployment_id"):
            identifiers["last_working_deployment_id"] = working["deployment_id"]
        if working.get("commit_sha"):
            identifiers["last_working_commit_sha"] = working["commit_sha"]
    parts = [
        (
            f"Recurred as {recurrence['incident_ref']} after verified recovery from "
            f"{recurrence['prior_repair_ref']}."
            if recurrence.get("after_verified_recovery")
            else (
                f"Same failure returned as {recurrence['incident_ref']} "
                f"after {recurrence['prior_repair_ref']}."
            )
        )
    ]
    if working:
        parts.append(f"Last known working revision: {_revision_label(working)}.")
    if recurrence.get("auto_repair_paused"):
        parts.append("Automatic repair attempts are paused while you review.")
    return {
        "key": "recurrence",
        "title": "Recurrence",
        "status": "recurred",
        "label": "Recurred after recovery"
        if recurrence.get("after_verified_recovery")
        else "Failure recurred",
        "detail": " ".join(parts),
        "at": _positive_time(recurrence.get("detected_at")),
        "identifiers": identifiers,
    }


def build_incident_timeline(
    incident: dict,
    target: Target | None,
    *,
    job: dict | None = None,
    record: dict | None = None,
    prior_incident: dict | None = None,
    prior_job: dict | None = None,
    prior_record: dict | None = None,
) -> dict | None:
    """Build the single incident timeline for an incident with a repair or recurrence link."""
    using_prior = job is None and (prior_job is not None or prior_record is not None)
    active_job = prior_job if using_prior else job
    active_record = prior_record if using_prior else record
    if active_job is None and active_record is None:
        return None

    environment = (active_record or prior_record or {}).get("environment") or target_environment(target)
    source_incident = prior_incident if (using_prior and prior_incident is not None) else incident
    steps = [
        {
            "key": "incident",
            "title": "Incident recorded",
            "status": "passed" if source_incident.get("status") == "resolved" else "warning",
            "label": (
                "Quiet"
                if source_incident.get("status") == "resolved" and source_incident.get("kind") in QUIET_KINDS
                else "Recovered"
                if source_incident.get("status") == "resolved"
                else "Open"
            ),
            "detail": (
                f"{source_incident['ref']} · {source_incident.get('kind', 'incident')} in {environment}"
                + (
                    f" ({source_incident['occurrences']} observations)"
                    if (source_incident.get("occurrences") or 1) > 1
                    else ""
                )
            ),
            "at": _positive_time(source_incident.get("opened")),
            "identifiers": {
                "incident_ref": source_incident["ref"],
                "target": source_incident["target"],
                "environment": environment,
            },
        },
        _patch_step(active_job),
        _pr_step(active_job, active_record),
        _deployment_step(active_record),
        _verification_step(active_record),
    ]
    recurrence = (active_record or {}).get("recurrence") or (
        (prior_record or {}).get("recurrence") if prior_record else None
    )
    if isinstance(recurrence, dict):
        steps.append(_recurrence_step(recurrence))

    if active_record:
        status = active_record["status"]
        label = active_record.get("label") or STATUS_LABELS.get(status, "Unverified")
        summary = active_record.get("summary") or ""
    elif active_job:
        status = "in_progress"
        label = STATUS_LABELS["in_progress"]
        summary = (
            "Draft PR is waiting for owner review and merge."
            if active_job["status"] == "pr_open"
            else active_job.get("summary") or "Repair attempt recorded; not merged or deployed."
        )
    else:
        status = "unknown"
        label = STATUS_LABELS["unknown"]
        summary = ""

    provider_revision = None
    if active_record:
        if active_record.get("deployment_status") == "rolled_back":
            provider_revision = active_record.get("rollback_revision") or active_record.get(
                "observed_deployment"
            )
        else:
            provider_revision = active_record.get("matched_deployment") or active_record.get(
                "observed_deployment"
            )

    last_working = (active_record or {}).get("last_known_working_revision") or (
        (prior_record or {}).get("last_known_working_revision") if prior_record else None
    )
    timeline = {
        "target": incident["target"],
        "environment": environment,
        "incident_ref": incident["ref"],
        "repair_ref": (active_job or {}).get("id") or (active_record or {}).get("repair_ref"),
        "prior_incident_ref": prior_incident["ref"]
        if prior_incident and prior_incident["ref"] != incident["ref"]
        else (
            recurrence.get("prior_incident_ref")
            if isinstance(recurrence, dict) and recurrence.get("prior_incident_ref") != incident["ref"]
            else None
        ),
        "reviewed_commit": valid_sha(
            (active_record or {}).get("reviewed_commit") or (active_job or {}).get("commit_sha")
        ),
        "merge_commit": valid_sha(
            (active_record or {}).get("merge_commit") or (active_job or {}).get("merge_commit_sha")
        ),
        "provider_revision": _compact_revision(provider_revision),
        "status": status,
        "label": label,
        "summary": summary,
        "manual_verification_required": bool((active_record or {}).get("manual_verification_required")),
        "verified_at": _positive_time((active_record or {}).get("verified_at")),
        "last_known_working_revision": _compact_revision(last_working),
        "recurrence": recurrence,
        "steps": steps,
    }
    return sanitize(timeline)


def public_verification_summary(record: dict | None) -> dict | None:
    if not isinstance(record, dict):
        return None
    result = {
        "status": record["status"],
        "label": record.get("label") or STATUS_LABELS.get(record["status"], "Unverified"),
        "summary": record.get("summary") or "",
        "environment": record.get("environment") or "production",
        "deployment_status": record.get("deployment_status"),
        "manual_verification_required": bool(record.get("manual_verification_required")),
        "verified_at": _positive_time(record.get("verified_at")),
        "provider_revision": _compact_revision(
            record.get("rollback_revision")
            if record.get("deployment_status") == "rolled_back"
            else record.get("matched_deployment") or record.get("observed_deployment")
        ),
        "last_known_working_revision": _compact_revision(record.get("last_known_working_revision")),
    }
    if recurrence := record.get("recurrence"):
        result["recurred_incident"] = recurrence.get("incident_ref")
        result["after_verified_recovery"] = bool(recurrence.get("after_verified_recovery"))
        result["auto_repair_paused"] = bool(recurrence.get("auto_repair_paused"))
    return sanitize(result)


def _deployment_key(target: Target) -> str:
    return f"deploy-first-seen:{target.id}:{target_environment_id(target)}"


def prune_verifications(store: Store, cutoff: float, targets: list[Target] | None):
    """Run in Store.prune's transaction. Keep the winner that governs each recurrence pause."""
    db = store.db
    # A late owner acknowledgement can make an older merge look newer by update time.
    # Use the same ordering as _merge_rank, including the numeric RF tie-break.
    db.execute(
        """
        DELETE FROM repair_verifications
        WHERE updated<? AND status IN ('verified','rolled_back','recurred')
        AND repair_id IN (
            SELECT repair_id FROM (
                SELECT repair_id, row_number() OVER (
                    PARTITION BY target,environment,condition_key
                    ORDER BY coalesce(json_extract(payload,'$.merged_at'),updated) DESC,
                             CAST(substr(repair_id,4) AS INTEGER) DESC
                ) AS position FROM repair_verifications
            ) WHERE position>1
        )
        AND (status!='recurred' OR json_extract(payload,'$.recurrence.auto_repair_paused')=0)
        """,
        (cutoff,),
    )
    db.execute("""
        DELETE FROM known_working_revisions WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY target,environment ORDER BY observed_at DESC,id DESC
                ) AS position FROM known_working_revisions
            ) WHERE position>10
        )
    """)
    db.execute(
        """
        DELETE FROM state WHERE name GLOB 'recurrence_alert:*' AND CAST(value AS REAL)<?
        AND name NOT IN (
            SELECT 'recurrence_alert:'||repair_id||':'||json_extract(payload,'$.recurrence.incident_ref')
            FROM repair_verifications WHERE status='recurred'
            AND json_extract(payload,'$.recurrence.incident_ref') IS NOT NULL
        )
    """,
        (cutoff,),
    )
    # A healthy deployment can stay live far longer than the retention window.
    # Standalone maintenance without config falls back to recent deployment observations.
    active = (
        None
        if targets is None
        else {_deployment_key(t) for t in targets if t.enabled and applicable(t, "deployment")}
    )
    for (name,) in db.execute(
        "SELECT name FROM state WHERE name GLOB 'deploy-first-seen:*' "
        "AND json_extract(value,'$.first_seen')<?",
        (cutoff,),
    ).fetchall():
        if active is None:
            keep = db.execute(
                "SELECT 1 FROM checks WHERE key='deployment' AND checked>=? "
                "AND instr(?, 'deploy-first-seen:'||target||':')=1 LIMIT 1",
                (cutoff, name),
            ).fetchone()
        else:
            keep = name in active
        if not keep:
            db.execute("DELETE FROM state WHERE name=?", (name,))


class _VerificationJob(NamedTuple):
    job: dict
    prior: dict | None
    saved: tuple[str | None, str | None, str | None]
    environment: str | None
    latest: bool

    @property
    def number(self) -> int:
        return int(self.job["id"][3:])


def _candidate_ids(store, targets, version):
    # Both counters are connection-local. A local write or a commit by *any*
    # other connection invalidates the IDs. Never cache evidence or owner decisions.
    db = store.db
    key = (version, db.total_changes, tuple(targets))
    cached = store.verification_candidates
    if cached and cached[0] == key:
        return cached[1]
    # Only the newest saved repair can win a condition. Load unsaved merges
    # too, because only their original evidence establishes their environment.
    # Unary plus removes TEXT affinity for the JSON expression index.
    rows = db.execute(
        f"""
        WITH scope AS (SELECT value FROM json_each(?)),
        conditions AS (
            SELECT DISTINCT target,condition_key,environment
            FROM repair_verifications WHERE target IN scope
        )
            SELECT (
                SELECT j.id FROM repair_jobs j WHERE j.status='merged' AND json_valid(j.payload)
                AND json_extract(j.payload,'$.evidence.target')=+c.target
                AND json_extract(j.payload,'$.evidence.key')=+c.condition_key
                AND EXISTS (
                    SELECT 1 FROM repair_verifications v
                    WHERE v.repair_id=printf('RF-%04d',j.id) AND v.environment=c.environment
                )
                ORDER BY {MERGED_ORDER} LIMIT 1
            ) FROM conditions c
            UNION ALL
            SELECT j.id FROM unverified_merges m CROSS JOIN repair_jobs j
            WHERE j.id=m.job_id AND json_extract(j.payload,'$.evidence.target') IN scope
        """,
        (json.dumps(list(targets)),),
    )
    ids = tuple(row[0] for row in rows if row[0] is not None)
    store.verification_candidates = (key, ids) if len(ids) <= 256 else None
    return ids


def _reconciliation_jobs(store: Store, targets: dict[str, Target], version: int) -> list[_VerificationJob]:
    db = store.db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repair_jobs'").fetchone():
        return []
    ids = _candidate_ids(store, targets, version)
    if not ids:
        return []
    rows = db.execute(
        """
        SELECT j.*, v.environment AS saved_environment, v.status AS saved_status, v.payload AS saved_payload
        FROM repair_jobs j LEFT JOIN repair_verifications v ON v.repair_id=printf('RF-%04d',j.id)
        WHERE j.id IN (SELECT value FROM json_each(?))
        ORDER BY j.id
    """,
        (json.dumps(ids),),
    )
    return _jobs_to_verify(rows, targets)


def _jobs_to_verify(rows, targets) -> list[_VerificationJob]:
    """Track current repairs and give every new merge an initial assessment."""
    candidates = []
    latest = {}
    for row in rows:
        data = dict(row)
        saved = (data.pop("saved_environment"), data.pop("saved_status"), data.pop("saved_payload"))
        prior = json.loads(saved[2]) if saved[2] is not None else None
        job = _decode_repair_row(data)
        ev = job.get("evidence") or {}
        if ev.get("target") not in targets or not ev.get("key"):
            continue
        environment, _ = recorded_repair_environment(job, prior, targets[ev["target"]])
        condition = (ev["target"], environment, ev["key"])
        rank = _merge_rank(job)
        if environment is not None and (condition not in latest or rank > latest[condition]):
            latest[condition] = rank
        candidates.append((job, prior, saved, condition, rank))

    work = []
    for job, prior, saved, condition, rank in candidates:
        current = latest.get(condition) == rank
        if current or prior is None:
            work.append(_VerificationJob(job, prior, saved, condition[1], current))
    return work


def _target_filter(targets):
    if len(targets) == 1:
        return "target=?", (next(iter(targets)),)
    return "target IN (SELECT value FROM json_each(?))", (json.dumps(list(targets)),)


def _verification_inputs(db, targets, conditions):
    # Event and query history can contain thousands of unrelated checks on the
    # same service. Fetch only the probes, coverage and exact incident keys in use.
    keys = {"deployment", "http", "http-probe", "http-latency", *conditions}
    state_keys = ["heartbeat"]
    for target in targets.values():
        keys.update(_required_coverage_keys(target))
        state_keys.extend(
            (
                f"log-poll:{target.id}:runtime-logs",
                f"log-poll:{target.id}:http-logs",
                _deployment_key(target),
            )
        )
    state = {
        row["name"]: json.loads(row["value"])
        for row in db.execute(
            "SELECT name, value FROM state WHERE name IN (SELECT value FROM json_each(?))",
            (json.dumps(state_keys),),
        )
    }
    predicate, params = _target_filter(targets)
    checks: dict[str, dict[str, dict]] = {}
    for row in db.execute(
        f"SELECT * FROM checks WHERE {predicate} AND key IN (SELECT value FROM json_each(?))",
        (*params, json.dumps(sorted(keys))),
    ):
        item = dict(row)
        item["evidence"] = json.loads(item["evidence"])
        checks.setdefault(item["target"], {})[item["key"]] = item
    return state, checks


class VerificationTracker:
    """Persist deployment verification state, working revisions, and one-time recurrence alerts."""

    def __init__(self, config: Config, store: Store):
        self.config, self.store = config, store

    def get(self, repair_id: str) -> dict | None:
        row = self.store.db.execute(
            "SELECT payload FROM repair_verifications WHERE repair_id=?", (repair_id,)
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list(self) -> list[dict]:
        return [
            json.loads(row["payload"])
            for row in self.store.db.execute("SELECT payload FROM repair_verifications ORDER BY updated DESC")
        ]

    def working_revisions(self, target_id: str, environment: str) -> list[dict]:
        env_id = sanitize(environment.strip().lower())
        rows = self.store.db.execute(
            "SELECT deployment_id,commit_sha,repository,source,repair_ref,incident_ref,observed_at "
            "FROM known_working_revisions WHERE target=? AND environment=? "
            "ORDER BY observed_at DESC, id DESC LIMIT 10",
            (target_id, env_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def _save_working_revision(
        self,
        target_id: str,
        environment: str,
        revision: dict,
        *,
        source: str,
        now: float,
        repair_ref: str | None = None,
        incident_ref: str | None = None,
    ):
        dep_id = revision.get("deployment_id")
        if not dep_id:
            return
        env_id = sanitize(environment.strip().lower())
        self.store.db.execute(
            """INSERT INTO known_working_revisions
            (target, environment, deployment_id, commit_sha, repository, source,
             repair_ref, incident_ref, observed_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(target, environment, deployment_id) DO UPDATE SET
                commit_sha=COALESCE(excluded.commit_sha, known_working_revisions.commit_sha),
                repository=COALESCE(excluded.repository, known_working_revisions.repository),
                source=CASE WHEN excluded.source='verified_recovery' THEN excluded.source
                            ELSE known_working_revisions.source END,
                repair_ref=COALESCE(excluded.repair_ref, known_working_revisions.repair_ref),
                incident_ref=COALESCE(excluded.incident_ref, known_working_revisions.incident_ref),
                observed_at=MAX(known_working_revisions.observed_at, excluded.observed_at)""",
            (
                target_id,
                env_id,
                str(dep_id),
                valid_sha(revision.get("commit_sha")),
                _valid_repo(revision.get("repository")),
                source,
                repair_ref,
                incident_ref,
                now,
            ),
        )
        self.store.db.execute(
            """DELETE FROM known_working_revisions WHERE target=? AND environment=?
            AND id NOT IN (
                SELECT id FROM known_working_revisions WHERE target=? AND environment=?
                ORDER BY observed_at DESC, id DESC LIMIT 10
            )""",
            (target_id, env_id, target_id, env_id),
        )

    def clear_recurrence_pause(self, repair_id: str) -> dict | None:
        """Record owner review of a recurrence so a later release may resume automatic repairs."""
        with self.store.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM repair_verifications WHERE repair_id=?", (repair_id,)
            ).fetchone()
            if not row:
                return None
            record = json.loads(row["payload"])
            recurrence = record.get("recurrence")
            if not isinstance(recurrence, dict):
                return record
            recurrence["auto_repair_paused"] = False
            db.execute(
                "UPDATE repair_verifications SET payload=?, updated=? WHERE repair_id=?",
                (json.dumps(record), time.time(), repair_id),
            )
            return record

    def auto_repair_paused(self, incident: dict, *, environment: str | None = None) -> dict | None:
        """Return an active unreviewed recurrence pause for this incident's target/environment/key."""
        target = next((t for t in self.config.targets if t.id == incident["target"]), None)
        env_id = (
            sanitize(environment.strip().lower())
            if isinstance(environment, str) and environment.strip()
            else target_environment_id(target)
        )
        rows = self.store.db.execute(
            "SELECT repair_id, payload FROM repair_verifications "
            "WHERE target=? AND environment=? AND condition_key=?",
            (incident["target"], env_id, incident["key"]),
        ).fetchall()
        if not rows:
            return None
        latest_record = None
        latest_rank = None
        for row in rows:
            candidate = json.loads(row["payload"])
            rank = _merge_rank(
                {
                    "id": row["repair_id"],
                    "merged_at": candidate.get("merged_at"),
                    "updated": candidate.get("merged_at"),
                }
            )
            if latest_rank is None or rank > latest_rank:
                latest_rank = rank
                latest_record = candidate
        record = latest_record
        if record is None or record.get("incident_ref") == incident["ref"]:
            return None
        recurrence = record.get("recurrence") or {}
        if record.get("status") == "recurred":
            # Respect an owner review clearing auto_repair_paused on this recurrence.
            return record if recurrence.get("auto_repair_paused", True) else None
        # A brand-new recurring incident opened after a merged repair before reconcile() ran.
        matched = record.get("matched_deployment")
        merged_at = _positive_time(record.get("merged_at")) or 0
        verified_at = _positive_time(record.get("verified_at"))
        deploy_boundary = max(
            merged_at,
            _positive_time((matched or {}).get("deployed_at"))
            or _positive_time((matched or {}).get("matched_at"))
            or merged_at,
        )
        post_deploy_since = max(
            deploy_boundary,
            _positive_time((matched or {}).get("verify_since")) or deploy_boundary,
        )
        cutoff = (
            max(post_deploy_since, verified_at)
            if (matched and verified_at)
            else (post_deploy_since if matched else merged_at)
        )
        if (incident.get("opened") or 0) < cutoff:
            return None
        if not _is_post_deploy_failure(
            incident,
            matched,
            cutoff,
            pre_deploy=record.get("pre_deploy_revision"),
            observed=record.get("observed_deployment") if matched else None,
        ):
            return None
        return record

    def _queue_recurrence_alert(self, record: dict, incident: dict, now: float) -> bool:
        recurrence = record.get("recurrence")
        if not recurrence or recurrence.get("alerted_at"):
            return False
        key = f"recurrence_alert:{record['repair_ref']}:{incident['ref']}"
        claimed = self.store.db.execute(
            "INSERT OR IGNORE INTO state(name, value) VALUES (?, ?)", (key, json.dumps(now))
        ).rowcount
        if not claimed:
            return False
        payload = sanitize({**incident, "event": "recurred", "recurrence": recurrence})
        # Replace an unsent initial open alert for the same recurring incident so the owner is alerted once.
        pending = self.store.db.execute(
            "SELECT id, payload FROM outbox WHERE json_extract(payload, '$.id')=? ORDER BY id DESC LIMIT 1",
            (incident["id"],),
        ).fetchone()
        if pending and json.loads(pending["payload"]).get("event") in {"opened", "reminder"}:
            self.store.db.execute(
                "UPDATE outbox SET payload=? WHERE id=?", (json.dumps(payload), pending["id"])
            )
        else:
            self.store.db.execute(
                "INSERT INTO outbox(payload, created) VALUES (?, ?)", (json.dumps(payload), now)
            )
        return True

    def _deployment_first_seen(self, target, checks, state, now):
        if not applicable(target, "deployment"):
            return None
        revision = extract_revision(checks.get("deployment"))
        if (
            not revision
            or not revision.get("deployment_id")
            or revision.get("rollback")
            or not _deployment_environment_matches(target, revision)
        ):
            return None
        key = _deployment_key(target)
        seen = state.get(key)
        deployment_id = str(revision["deployment_id"])
        if isinstance(seen, dict) and seen.get("deployment_id") == deployment_id:
            if first_seen := _positive_time(seen.get("first_seen")):
                return first_seen
        first_seen = _positive_time(revision.get("checked")) or now
        state[key] = {"deployment_id": deployment_id, "first_seen": first_seen}
        self.store.db.execute(
            "INSERT OR REPLACE INTO state(name, value) VALUES (?, ?)", (key, json.dumps(state[key]))
        )
        return first_seen

    def _observe_deployments(self, scope, state, checks_by_target, now):
        db = self.store.db
        predicate, params = _target_filter(scope)
        open_counts: dict[str, int] = {}
        for row in db.execute(
            "SELECT target, count(*) AS total FROM incidents "
            f"WHERE {predicate} AND status='open' AND kind!='monitoring' GROUP BY target",
            params,
        ):
            open_counts[row["target"]] = row["total"]

        for target in scope.values():
            target_checks = checks_by_target.get(target.id, {})
            env_id = target_environment_id(target)
            first_seen = self._deployment_first_seen(target, target_checks, state, now)
            working = _target_is_working(
                target,
                target_checks,
                state,
                open_counts.get(target.id, 0),
                now,
                first_seen=first_seen,
            )
            if working:
                self._save_working_revision(
                    target.id,
                    env_id,
                    working,
                    source="healthy_checks",
                    now=now,
                )

    def _assess_repair(self, task, incident, target, checks, state, now, *, archived):
        job, prior = task.job, task.prior
        db = self.store.db
        live_env_id = target_environment_id(target)
        newer = []
        if task.latest and task.environment is not None and task.environment == live_env_id:
            inc_id = incident.get("id") or _incident_num_from_ref(job["incident"]) or 0
            saved_rec_ref = ((prior or {}).get("recurrence") or {}).get("incident_ref")
            newer = _recurrence_candidates(db, incident["target"], incident["key"], inc_id, saved_rec_ref)
        working_rows = (
            self.working_revisions(target.id, task.environment) if task.environment is not None else []
        )
        return evaluate_verification(
            job,
            incident,
            target,
            checks,
            state,
            newer,
            working_rows,
            prior,
            now,
            incident_archived=archived,
        )

    def _record_verification(self, task, incident, target, record, incidents_by_ref, now):
        job, rec_env_id = task.job, task.environment
        db = self.store.db
        if rec_env_id is not None and record["status"] == "verified" and record.get("verified_revision"):
            self._save_working_revision(
                target.id,
                rec_env_id,
                record["verified_revision"],
                source="verified_recovery",
                now=record["verified_at"] or now,
                repair_ref=job["id"],
                incident_ref=incident["ref"],
            )
        if record["status"] == "recurred" and record.get("recurrence"):
            rec_ref = record["recurrence"]["incident_ref"]
            rec_incident = incidents_by_ref.get(rec_ref) or self.store.incident(rec_ref)
            if rec_incident and self._queue_recurrence_alert(record, rec_incident, now):
                record["recurrence"]["alerted_at"] = now
        store_env = rec_env_id or "unknown"
        serialized = json.dumps(record)
        if task.saved != (store_env, record["status"], serialized):
            db.execute(
                """INSERT OR REPLACE INTO repair_verifications
                (repair_id, incident_ref, target, environment, condition_key, incident_kind,
                 status, updated, payload)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    job["id"],
                    incident["ref"],
                    target.id,
                    store_env,
                    incident["key"],
                    incident["kind"],
                    record["status"],
                    now,
                    serialized,
                ),
            )

    def _reconcile_batch(self, batch, targets, now, *, observe):
        db = self.store.db
        refs = [num for task in batch if (num := _incident_num_from_ref(task.job["incident"])) is not None]
        incidents_by_ref = {}
        if refs:
            for row in db.execute(
                "SELECT * FROM incidents WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(refs),)
            ):
                item = Store.incident_dict(row)
                incidents_by_ref[item["ref"]] = item
        conditions = {
            (incidents_by_ref.get(task.job["incident"]) or task.job["evidence"])["key"] for task in batch
        }
        state, checks_by_target = _verification_inputs(db, targets, conditions)
        if observe:
            self._observe_deployments(targets, state, checks_by_target, now)
        results = []
        for task in batch:
            incident = incidents_by_ref.get(task.job["incident"]) or task.job["evidence"]
            target = targets.get(incident["target"])
            if not target:
                continue
            record = self._assess_repair(
                task,
                incident,
                target,
                checks_by_target.get(target.id, {}),
                state,
                now,
                archived=task.job["incident"] not in incidents_by_ref,
            )
            self._record_verification(task, incident, target, record, incidents_by_ref, now)
            results.append(record)
        return results

    def reconcile(self, *, target_id: str | None = None, now: float | None = None) -> list[dict]:
        """Use one consistent snapshot per bounded batch. Retry conflicts at the worker boundary."""
        now = time.time() if now is None else now
        targets = {
            t.id: t for t in self.config.targets if t.enabled and (target_id is None or t.id == target_id)
        }
        if not targets:
            return []
        results = []
        version = upper = None
        work: list[_VerificationJob] = []
        after = offset = 0
        while True:
            with self.store.db as db, sanitizing_batch():
                # A deferred read becomes a writer only when a change is necessary.
                # SQLite rejects stale WAL snapshots on upgrade. Between committed
                # batches, re-read the plan if a different process wrote a decision,
                # merged a PR or pruned the history. Never chase new jobs indefinitely.
                db.execute("BEGIN")
                current = db.execute("PRAGMA data_version").fetchone()[0]
                if version is None or current != version:
                    work = _reconciliation_jobs(self.store, targets, current)
                    if upper is None:
                        upper = work[-1].number if work else 0
                    else:
                        work = [task for task in work if after < task.number <= upper]
                    offset = 0
                    version = current
                batch = work[offset : offset + 100]
                results.extend(self._reconcile_batch(batch, targets, now, observe=after == 0))
                offset += len(batch)
                if offset >= len(work):
                    return results
                after = batch[-1].number


def _recurrence_candidates(
    db: sqlite3.Connection,
    target_id: str,
    condition_key: str,
    after_id: int,
    saved_incident_ref: str | None = None,
) -> list[dict]:
    """Read only open candidates and any saved recurrence incident for bounded lookups."""
    saved_id = None
    if isinstance(saved_incident_ref, str) and saved_incident_ref.upper().startswith("OW-"):
        try:
            saved_id = int(saved_incident_ref[3:])
        except ValueError:
            saved_id = None
    if saved_id is not None:
        rows = db.execute(
            "SELECT * FROM incidents WHERE target=? AND key=? AND id>? "
            "AND (status='open' OR id=?) ORDER BY id DESC LIMIT 5",
            (target_id, condition_key, after_id, saved_id),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM incidents WHERE target=? AND key=? AND id>? "
            "AND status='open' ORDER BY id DESC LIMIT 5",
            (target_id, condition_key, after_id),
        ).fetchall()
    return [Store.incident_dict(row) for row in rows]


def _decode_repair_row(row: sqlite3.Row | dict) -> dict:
    item = dict(row)
    item.update(json.loads(item.pop("payload")))
    item["id"] = f"RF-{item['id']:04d}"
    return item


def _repair_num_from_ref(ref: Any) -> int | None:
    if isinstance(ref, str) and ref.upper().startswith("RF-"):
        try:
            return int(ref[3:])
        except ValueError:
            return None
    return None


def _incident_num_from_ref(ref: Any) -> int | None:
    if isinstance(ref, str) and ref.upper().startswith("OW-"):
        try:
            return int(ref[3:])
        except ValueError:
            return None
    return None


def load_read_only_timelines(
    db: sqlite3.Connection,
    config: Config,
    incidents: list[dict],
    now: float,
    *,
    include_summaries: bool = True,
    repair_ids: list[str] | set[str] | None = None,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Compute read-only incident timelines and bounded merged-repair verification summaries."""
    targets = {t.id: t for t in config.targets if t.enabled}
    enabled_incidents = [inc for inc in incidents if inc.get("target") in targets]
    requested_ids: set[str] | None = None
    if not include_summaries:
        requested_ids = set()
    elif repair_ids is not None:
        requested_ids = {rid.upper() for rid in repair_ids if _repair_num_from_ref(rid) is not None}
    if not enabled_incidents and requested_ids == set():
        return {}, {}
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('repair_jobs','repair_verifications','known_working_revisions')"
        )
    }
    if "repair_jobs" not in tables or not targets:
        return {}, {}

    jobs_by_id: dict[str, dict] = {}
    jobs_by_incident: dict[str, dict[str, dict]] = {}

    def record_job(row: sqlite3.Row) -> dict | None:
        item = _decode_repair_row(row)
        ev = item.get("evidence") or {}
        if ev.get("target") not in targets:
            return None
        jobs_by_id[item["id"]] = item
        jobs_by_incident.setdefault(item["incident"], {})[item["id"]] = item
        return item

    # 1. Load attempts attached to visible incidents.
    if enabled_incidents:
        refs = sorted({inc["ref"] for inc in enabled_incidents})
        ref_placeholders = ",".join("?" for _ in refs)
        for row in db.execute(
            f"SELECT * FROM repair_jobs WHERE incident IN ({ref_placeholders}) ORDER BY id ASC",
            tuple(refs),
        ):
            record_job(row)

    # 2. Load requested repairs (or bounded recent merged repairs when repair_ids is omitted).
    if requested_ids is not None:
        missing_nums = sorted(
            {
                num
                for rid in requested_ids
                if rid not in jobs_by_id and (num := _repair_num_from_ref(rid)) is not None
            }
        )
        if missing_nums:
            num_placeholders = ",".join("?" for _ in missing_nums)
            for row in db.execute(
                f"SELECT * FROM repair_jobs WHERE id IN ({num_placeholders}) ORDER BY id ASC",
                tuple(missing_nums),
            ):
                record_job(row)
    else:
        target_placeholders = ",".join("?" for _ in targets)
        recent_rows = db.execute(
            "SELECT * FROM repair_jobs WHERE status='merged' "
            f"AND json_extract(payload,'$.evidence.target') IN ({target_placeholders}) "
            "ORDER BY id DESC LIMIT 100",
            tuple(targets),
        ).fetchall()
        for row in reversed(recent_rows):
            record_job(row)

    # 3. Discover environment-scoped latest merged predecessors for visible incidents and loaded merges.
    incident_conditions = {
        (inc["target"], inc["key"]) for inc in enabled_incidents if inc.get("target") and inc.get("key")
    }
    loaded_merged_conditions = {
        ((job.get("evidence") or {}).get("target"), (job.get("evidence") or {}).get("key"))
        for job in jobs_by_id.values()
        if job["status"] == "merged"
        and (job.get("evidence") or {}).get("target")
        and (job.get("evidence") or {}).get("key")
    }
    scan_conditions = incident_conditions | loaded_merged_conditions
    predecessor_scan_jobs: dict[str, dict] = {}
    for cond_target, cond_key in scan_conditions:
        for row in db.execute(
            "SELECT * FROM repair_jobs WHERE status='merged' "
            "AND json_extract(payload,'$.evidence.target')=? "
            "AND json_extract(payload,'$.evidence.key')=? "
            "ORDER BY COALESCE(json_extract(payload,'$.merged_at'), updated) DESC, id DESC LIMIT 20",
            (cond_target, cond_key),
        ):
            item = _decode_repair_row(row)
            if (item.get("evidence") or {}).get("target") in targets:
                predecessor_scan_jobs[item["id"]] = item
        if "repair_verifications" in tables and cond_target in targets:
            live_env = target_environment_id(targets[cond_target])
            ver_row = db.execute(
                "SELECT repair_id FROM repair_verifications "
                "WHERE target=? AND environment=? AND condition_key=? "
                "ORDER BY COALESCE(json_extract(payload,'$.merged_at'), updated) DESC, "
                "CAST(SUBSTR(repair_id, 4) AS INTEGER) DESC LIMIT 1",
                (cond_target, live_env, cond_key),
            ).fetchone()
            if ver_row:
                rep_id = ver_row["repair_id"]
                if rep_id not in jobs_by_id and rep_id not in predecessor_scan_jobs:
                    rep_num = _repair_num_from_ref(rep_id)
                    if rep_num is not None:
                        job_row = db.execute("SELECT * FROM repair_jobs WHERE id=?", (rep_num,)).fetchone()
                        if job_row and job_row["status"] == "merged":
                            item = _decode_repair_row(job_row)
                            if (item.get("evidence") or {}).get("target") in targets:
                                predecessor_scan_jobs[item["id"]] = item

    candidate_merged: dict[str, dict] = {
        jid: job for jid, job in jobs_by_id.items() if job["status"] == "merged"
    }
    candidate_merged.update(predecessor_scan_jobs)

    # Batch-load saved verifications only for candidate merged jobs.
    saved_verifications: dict[str, dict] = {}
    if "repair_verifications" in tables and candidate_merged:
        cand_ids = sorted(candidate_merged)
        cand_placeholders = ",".join("?" for _ in cand_ids)
        for row in db.execute(
            f"SELECT repair_id, payload FROM repair_verifications WHERE repair_id IN ({cand_placeholders})",
            tuple(cand_ids),
        ):
            saved_verifications[row["repair_id"]] = json.loads(row["payload"])

    # Determine latest merged repair per (target, recorded_environment_id, condition_key) by merge time.
    latest_merged_by_condition: dict[tuple[str, str, str], tuple[tuple[float, int], str]] = {}
    job_env_ids: dict[str, str | None] = {}
    for job in sorted(candidate_merged.values(), key=_merge_rank):
        ev = job.get("evidence") or {}
        if ev.get("target") and ev.get("key"):
            rec_env_id, _ = recorded_repair_environment(
                job, saved_verifications.get(job["id"]), targets.get(ev["target"])
            )
            job_env_ids[job["id"]] = rec_env_id
            if rec_env_id is not None:
                cond_key = (ev["target"], rec_env_id, ev["key"])
                rank = _merge_rank(job)
                current = latest_merged_by_condition.get(cond_key)
                if current is None or rank > current[0]:
                    latest_merged_by_condition[cond_key] = (rank, job["id"])

    # Choose only the bounded set of merged jobs that actually need evaluation.
    eval_ids: set[str] = set()
    if requested_ids is not None:
        eval_ids.update(rid for rid in requested_ids if rid in candidate_merged)
    else:
        eval_ids.update(jid for jid, job in jobs_by_id.items() if job["status"] == "merged")
    for inc in enabled_incidents:
        attempts = sorted(
            jobs_by_incident.get(inc["ref"], {}).values(),
            key=lambda j: _repair_num_from_ref(j["id"]) or 0,
        )
        if attempts and attempts[-1]["status"] == "merged":
            eval_ids.add(attempts[-1]["id"])
        live_env = target_environment_id(targets[inc["target"]])
        if inc.get("key"):
            winner = latest_merged_by_condition.get((inc["target"], live_env, inc["key"]))
            if winner:
                eval_ids.add(winner[1])

    eval_jobs = sorted(
        (candidate_merged[jid] for jid in eval_ids if jid in candidate_merged),
        key=_merge_rank,
    )
    scoped_targets = {inc["target"] for inc in enabled_incidents} | {
        (job.get("evidence") or {}).get("target")
        for job in eval_jobs
        if (job.get("evidence") or {}).get("target") in targets
    }
    if not scoped_targets:
        return {}, {}

    scope = {identity: targets[identity] for identity in scoped_targets}
    conditions = {key for job in eval_jobs if (key := (job.get("evidence") or {}).get("key"))}
    state, checks_by_target = _verification_inputs(db, scope, conditions)
    target_placeholders = ",".join("?" for _ in scoped_targets)
    working_by_key: dict[tuple[str, str], list[dict]] = {}
    if "known_working_revisions" in tables:
        for row in db.execute(
            "SELECT target,environment,deployment_id,commit_sha,repository,source,"
            "repair_ref,incident_ref,observed_at FROM known_working_revisions "
            f"WHERE target IN ({target_placeholders}) ORDER BY observed_at DESC, id DESC",
            tuple(scoped_targets),
        ):
            working_by_key.setdefault((row["target"], row["environment"]), []).append(dict(row))

    # Batch-fetch any missing incidents referenced by evaluated merged repairs.
    incident_by_ref = {item["ref"]: item for item in enabled_incidents}
    missing_incident_nums = sorted(
        {
            num
            for job in eval_jobs
            if job["incident"] not in incident_by_ref
            and (num := _incident_num_from_ref(job["incident"])) is not None
        }
    )
    if missing_incident_nums:
        inc_placeholders = ",".join("?" for _ in missing_incident_nums)
        for row in db.execute(
            f"SELECT * FROM incidents WHERE id IN ({inc_placeholders})",
            tuple(missing_incident_nums),
        ):
            item = Store.incident_dict(row)
            incident_by_ref[item["ref"]] = item

    # Evaluate only the bounded set of merged repairs against live checks & monitor liveness.
    records_by_repair: dict[str, dict] = {}
    recurrence_by_incident: dict[str, tuple[dict, dict, dict]] = {}
    for job in eval_jobs:
        inc = incident_by_ref.get(job["incident"]) or job.get("evidence")
        if not inc or inc.get("target") not in targets or not inc.get("key"):
            continue
        target = targets[inc["target"]]
        saved = saved_verifications.get(job["id"])
        rec_env_id = (
            job_env_ids[job["id"]]
            if job["id"] in job_env_ids
            else recorded_repair_environment(job, saved, target)[0]
        )
        live_env_id = target_environment_id(target)
        winner = (
            latest_merged_by_condition.get((inc["target"], rec_env_id, inc["key"]))
            if rec_env_id is not None
            else None
        )
        is_latest = bool(winner and winner[1] == job["id"])
        newer = []
        if is_latest and rec_env_id is not None and rec_env_id == live_env_id:
            inc_id = inc.get("id") or _incident_num_from_ref(job["incident"]) or 0
            saved_rec_ref = ((saved or {}).get("recurrence") or {}).get("incident_ref")
            newer = _recurrence_candidates(db, inc["target"], inc["key"], inc_id, saved_rec_ref)
        record = evaluate_verification(
            job,
            inc,
            target,
            checks_by_target.get(target.id, {}),
            state,
            newer,
            working_by_key.get((target.id, rec_env_id), []) if rec_env_id is not None else [],
            saved,
            now,
            incident_archived=job["incident"] not in incident_by_ref,
        )
        records_by_repair[job["id"]] = record
        rec = record.get("recurrence")
        if rec and rec.get("incident_ref"):
            recurrence_by_incident[rec["incident_ref"]] = (inc, job, record)

    timelines_by_incident: dict[str, dict] = {}
    for inc in enabled_incidents:
        ref = inc["ref"]
        target = targets[inc["target"]]
        attempts = sorted(
            jobs_by_incident.get(ref, {}).values(),
            key=lambda j: _repair_num_from_ref(j["id"]) or 0,
        )
        latest_job = attempts[-1] if attempts else None
        latest_record = records_by_repair.get(latest_job["id"]) if latest_job else None
        prior_tuple = recurrence_by_incident.get(ref)
        prior_inc, prior_job, prior_record = prior_tuple if prior_tuple else (None, None, None)
        timeline = build_incident_timeline(
            inc,
            target,
            job=latest_job,
            record=latest_record,
            prior_incident=prior_inc,
            prior_job=prior_job,
            prior_record=prior_record,
        )
        if timeline:
            timelines_by_incident[ref] = timeline

    if include_summaries:
        summary_ids = requested_ids if requested_ids is not None else set(records_by_repair)
        verification_summaries = {
            repair_id: public_verification_summary(records_by_repair[repair_id])
            for repair_id in summary_ids
            if repair_id in records_by_repair and records_by_repair[repair_id]
        }
    else:
        verification_summaries = {}
    return timelines_by_incident, verification_summaries
