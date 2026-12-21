"""Acceptance fixtures for deployed repair verification, single incident timelines, and recurrences."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from opswatch import verification
from opswatch.agent import Agent
from opswatch.cloud_bridge import relay_snapshot
from opswatch.cloud_relay import validate_sync
from opswatch.config import Config
from opswatch.connectors import Collector
from opswatch.dashboard import application, snapshot
from opswatch.formatting import incident_message
from opswatch.health import health_report, health_text
from opswatch.repairs import Repairs, RepairWorker
from opswatch.service import Service
from opswatch.storage import Store, retry_write
from opswatch.telegram import Telegram
from opswatch.types import Observation
from opswatch.verification import VerificationTracker

SHA_OLD = "1" * 40
SHA_REVIEWED = "2" * 40
SHA_MERGED = "3" * 40
SHA_UNRELATED = "4" * 40
SHA_NEXT = "5" * 40
SHA_WORKING = "0" * 40


def _config(tmp_path, *, kind="railway", logs=True, url="https://app.example.com/health", auto_fix=True):
    target = {
        "id": "web",
        "name": "Store API",
        "kind": kind,
        "interval_seconds": 60,
        "environment": "production",
        "repair_repo": "web",
    }
    if kind == "railway":
        target.update(project="proj-1", service="svc-1", logs=logs, url=url)
    elif kind == "vercel":
        target.update(project="store-web", logs=logs, url=url)
    else:
        target.update(url=url or "https://app.example.com/health")
    return Config.model_validate(
        {
            "data_dir": str(tmp_path),
            "failures_before_alert": 1,
            "recoveries_before_alert": 1,
            "reminder_seconds": 3600,
            "repair": {
                "enabled": True,
                "auto_fix": auto_fix,
                "auto_fix_delay_seconds": 0,
                "auto_fix_cooldown_seconds": 0,
                "max_per_day": 10,
                "repositories": [
                    {"id": "web", "github": "owner/web", "base": "main", "checks": [["true"]]},
                ],
            },
            "targets": [target],
        }
    )


def _observe_deployment(
    store: Store,
    cfg: Config,
    *,
    deployment_id: str | None,
    commit_sha: str | None,
    now: float,
    healthy: bool | None = True,
    state: str = "SUCCESS",
    repository: str | None = "owner/web",
    deployed_at: float | None = None,
    rollback: bool = False,
    deployment_target: str | None = None,
):
    evidence = {
        "status": state,
        "state": state,
        "deployment_id": deployment_id,
        "environment": "production",
    }
    if commit_sha is not None:
        evidence["commit_sha"] = commit_sha
    if repository is not None:
        evidence["repository"] = repository
    if deployed_at is not None:
        evidence["deployed_at"] = deployed_at
    if rollback:
        evidence["rollback"] = True
    if deployment_target is not None:
        evidence["deployment_target"] = deployment_target
    store.observe(
        Observation("web", "deployment", "deployment", healthy, f"Deploy {state}", evidence), cfg, now
    )


def _observe_probes_and_coverage(
    store: Store,
    cfg: Config,
    now: float,
    *,
    http_healthy: bool | None = True,
    http_status: int = 200,
    challenged: bool = False,
    collector_healthy: bool = True,
    processing_healthy: bool = True,
    runtime_logs_healthy: bool | None = True,
    http_logs_healthy: bool | None = True,
    log_checked: float | None = None,
    probe_checked: float | None = None,
    include_http_logs: bool = True,
):
    probe_at = now if probe_checked is None else probe_checked
    log_at = now if log_checked is None else log_checked
    http_ev = {"url": "https://app.example.com/health", "http_status": http_status, "latency_ms": 45.0}
    if challenged:
        http_ev["mitigation"] = "challenge"
        http_healthy = None
    store.observe(
        Observation("web", "http", "availability", http_healthy, "HTTP probe", http_ev, immediate=True),
        cfg,
        probe_at,
    )
    store.observe(
        Observation(
            "web",
            "http-probe",
            "monitoring",
            False if challenged else True,
            "Probe challenge" if challenged else "Probe ok",
            {"mitigation": "challenge"} if challenged else {},
        ),
        cfg,
        probe_at,
    )
    store.observe(Observation("web", "collector", "monitoring", collector_healthy, "Collector"), cfg, now)
    store.observe(Observation("web", "processing", "monitoring", processing_healthy, "Processing"), cfg, now)
    if runtime_logs_healthy is not None:
        store.observe(
            Observation(
                "web",
                "runtime-logs",
                "monitoring",
                runtime_logs_healthy,
                "Runtime logs",
                {"records": 1000 if not runtime_logs_healthy else 10, "limit": 1000},
                checkpoint={"log-poll:web:runtime-logs": log_at} if runtime_logs_healthy else {},
            ),
            cfg,
            log_at,
        )
    if include_http_logs and http_logs_healthy is not None:
        store.observe(
            Observation(
                "web",
                "http-logs",
                "monitoring",
                http_logs_healthy,
                "HTTP logs",
                {"records": 1000 if not http_logs_healthy else 10, "limit": 1000},
                checkpoint={"log-poll:web:http-logs": log_at} if http_logs_healthy else {},
            ),
            cfg,
            log_at,
        )


def _create_merged_repair(
    cfg: Config,
    store: Store,
    *,
    now: float,
    kind: str = "availability",
    key: str = "http",
    merge_commit: str | None = SHA_MERGED,
    reviewed_commit: str | None = SHA_REVIEWED,
    merged_head: str | None = None,
    pre_deploy_id: str | None = "dep-old",
    pre_deploy_sha: str | None = SHA_OLD,
):
    store.set("heartbeat", now)
    if pre_deploy_id or pre_deploy_sha:
        _observe_deployment(
            store,
            cfg,
            deployment_id=pre_deploy_id,
            commit_sha=pre_deploy_sha,
            now=now - 10,
            deployed_at=now - 300,
        )
    evidence = (
        {"http_status": 503, "url": "https://app.example.com/health"}
        if kind == "availability"
        else {
            "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
            "path": "/api/orders",
            "status": 500,
            "deployment_id": pre_deploy_id,
            "timestamp": now - 5,
        }
    )
    incident = store.observe(
        Observation("web", key, kind, False, "Production failure", evidence, "critical", immediate=True),
        cfg,
        now - 5,
    )
    jobs = Repairs(cfg, store)
    job = jobs.enqueue(incident["ref"], "owner")
    updates = {
        "base_sha": pre_deploy_sha or SHA_OLD,
        "checks": ["pytest"],
        "reviews": [
            {"role": "bugs", "round": 1, "verdict": "pass", "summary": "ok", "findings": []},
            {"role": "quality", "round": 1, "verdict": "pass", "summary": "ok", "findings": []},
        ],
        "review_round": 1,
        "pr_url": "https://github.com/owner/web/pull/42",
        "merged_at": now,
    }
    if reviewed_commit:
        updates["commit_sha"] = reviewed_commit
    if merge_commit:
        updates["merge_commit_sha"] = merge_commit
    if merged_head:
        updates["merged_head_sha"] = merged_head
    jobs.update(job["id"], "merged", **updates)
    return incident, jobs.get(job["id"])


async def test_connectors_extract_sanitized_deployment_revisions_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVATE_DEPLOY_SECRET", "super-secret-value-12345")
    cfg = _config(tmp_path, kind="railway", logs=False, url=None)
    store = Store(cfg.data_dir)
    railway_payload = [
        {
            "id": "dep-rw-1",
            "status": "SUCCESS",
            "updatedAt": "2026-12-20T12:00:00Z",
            "meta": {
                "commitHash": SHA_MERGED,
                "repo": "owner/web",
                "branch": "main",
                "commitMessage": "secret super-secret-value-12345 token=abc",
                "privateBlob": "should-never-be-stored",
            },
        }
    ]

    async def fake_run(argv, **kwargs):
        return json.dumps(railway_payload)

    monkeypatch.setattr("opswatch.connectors.run", fake_run)
    async with httpx.AsyncClient() as client:
        items, _ = await Collector(cfg, store, client).collect(cfg.targets[0])
    dep = next(item for item in items if item.key == "deployment")
    assert dep.evidence["deployment_id"] == "dep-rw-1"
    assert dep.evidence["commit_sha"] == SHA_MERGED
    assert dep.evidence["repository"] == "owner/web"
    assert dep.evidence["branch"] == "main"
    assert dep.evidence["deployed_at"] > 0
    assert "should-never-be-stored" not in str(dep.evidence)
    assert "super-secret-value-12345" not in str(dep.evidence)

    vercel_cfg = _config(tmp_path / "v", kind="vercel", logs=False, url=None)
    vercel_payload = {
        "deployments": [
            {
                "uid": "dpl_123",
                "state": "READY",
                "url": "store-abc.vercel.app",
                "createdAt": 1_793_000_000_000,
                "target": "production",
                "meta": {
                    "githubCommitSha": SHA_MERGED,
                    "githubCommitOrg": "owner",
                    "githubCommitRepo": "web",
                    "githubCommitRef": "main",
                    "githubCommitMessage": "contains private-email@example.com",
                },
            }
        ]
    }
    monkeypatch.setattr(
        "opswatch.connectors.run", lambda argv, **kwargs: _async_val(json.dumps(vercel_payload))
    )
    async with httpx.AsyncClient() as client:
        v_items, _ = await Collector(vercel_cfg, store, client).collect(vercel_cfg.targets[0])
    v_dep = next(item for item in v_items if item.key == "deployment")
    assert v_dep.evidence["deployment_id"] == "dpl_123"
    assert v_dep.evidence["commit_sha"] == SHA_MERGED
    assert v_dep.evidence["repository"] == "owner/web"
    assert v_dep.evidence["environment"] == "production"
    assert v_dep.evidence["deployment_target"] == "production"
    assert "private-email" not in str(v_dep.evidence)
    store.close()


async def _async_val(value):
    return value


async def test_pr_reconciliation_records_merge_commit_and_starts_awaiting_deployment(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-1", commit_sha=SHA_OLD, now=now - 10, deployed_at=now - 200
    )
    incident = store.observe(
        Observation(
            "web", "http", "availability", False, "Down", {"http_status": 503}, "critical", immediate=True
        ),
        cfg,
        now - 5,
    )
    worker = RepairWorker(cfg, store)
    job = worker.jobs.enqueue(incident["ref"], "owner")
    url = "https://github.com/owner/web/pull/42"
    worker.jobs.update(job["id"], "pr_open", pr_url=url, commit_sha=SHA_REVIEWED, base_sha=SHA_OLD)

    async def fake_gh(argv, **kwargs):
        assert "mergeCommit" in argv[7]
        return json.dumps(
            {
                "url": url,
                "state": "MERGED",
                "mergedAt": "2026-12-20T12:00:00Z",
                "mergeCommit": {"oid": SHA_MERGED},
                "headRefOid": SHA_REVIEWED,
                "isCrossRepository": False,
                "headRefName": job["branch"],
                "baseRefName": "main",
            }
        )

    monkeypatch.setattr("opswatch.repairs.run", fake_gh)
    await worker.reconcile_pr()
    merged = worker.jobs.get(job["id"])
    assert merged["status"] == "merged"
    assert merged["merge_commit_sha"] == SHA_MERGED
    assert merged["merged_at"] > 0

    record = VerificationTracker(cfg, store).get(job["id"])
    assert record["status"] == "awaiting_deployment"
    assert record["label"] == "Awaiting deployment"
    assert record["target"] == "web"
    assert record["environment"] == "production"
    assert record["incident_ref"] == incident["ref"]
    assert record["repair_ref"] == job["id"]
    assert record["reviewed_commit"] == SHA_REVIEWED
    assert record["merge_commit"] == SHA_MERGED
    assert record["observed_deployment"]["deployment_id"] == "dep-1"
    store.close()


async def test_fixture_merged_change_with_no_rollout_awaits_deployment(tmp_path):
    """Acceptance fixture 1: merged change with no rollout never produces a verified state."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    incident, job = _create_merged_repair(cfg, store, now=now - 60)
    # Probes and coverage are healthy, but deployment is still the old pre-merge revision.
    _observe_probes_and_coverage(store, cfg, now)
    _observe_deployment(
        store, cfg, deployment_id="dep-old", commit_sha=SHA_OLD, now=now, deployed_at=now - 360
    )

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "awaiting_deployment"
    assert record["label"] == "Awaiting deployment"
    assert record["deployment_status"] == "awaiting_deployment"
    assert record["verified_at"] is None

    # Dashboard snapshot and incident detail expose the single timeline without mutating SQLite.
    before = list(store.db.iterdump())
    snap = snapshot(cfg)
    assert list(store.db.iterdump()) == before
    timeline = snap["incidents"][0]["timeline"]
    assert timeline["status"] == "awaiting_deployment"
    assert timeline["label"] == "Awaiting deployment"
    assert timeline["target"] == "web"
    assert timeline["environment"] == "production"
    assert timeline["incident_ref"] == incident["ref"]
    assert timeline["repair_ref"] == job["id"]
    assert timeline["reviewed_commit"] == SHA_REVIEWED
    assert timeline["merge_commit"] == SHA_MERGED
    assert timeline["provider_revision"]["deployment_id"] == "dep-old"
    assert [step["key"] for step in timeline["steps"]] == [
        "incident",
        "patch",
        "pr",
        "deployment",
        "verification",
    ]
    assert snap["repairs"][0]["verification"]["status"] == "awaiting_deployment"
    # Cloud relay accepts the timeline payload cleanly.
    validate_sync({"snapshot": relay_snapshot(cfg)})
    # Repeated observations do not queue duplicate repair work.
    assert Repairs(cfg, store).enqueue_automatic(now) == []
    assert len(Repairs(cfg, store).list()) == 1
    store.close()


@pytest.mark.parametrize(
    ("scenario", "expected_status", "expected_dep_status"),
    [
        ("unrelated_commit", "awaiting_deployment", "unrelated_deployment"),
        ("unrelated_repo", "awaiting_deployment", "unrelated_deployment"),
        ("preview_target", "awaiting_deployment", "unrelated_deployment"),
        ("missing_commit_link", "unknown", "unknown"),
    ],
)
def test_fixture_unrelated_deployment_and_unreliable_provider_link(
    tmp_path, scenario, expected_status, expected_dep_status
):
    """Acceptance fixture 2: unrelated rollout stays awaiting deployment; missing link is unknown."""
    cfg = _config(tmp_path, kind="vercel" if scenario == "preview_target" else "railway")
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 60)
    kwargs = {
        "unrelated_commit": {"deployment_id": "dep-other", "commit_sha": SHA_UNRELATED},
        "unrelated_repo": {"deployment_id": "dep-other", "commit_sha": SHA_MERGED, "repository": "other/app"},
        "preview_target": {
            "deployment_id": "dep-preview",
            "commit_sha": SHA_MERGED,
            "deployment_target": "preview",
        },
        "missing_commit_link": {"deployment_id": "dep-docker", "commit_sha": None},
    }[scenario]
    _observe_deployment(store, cfg, now=now, deployed_at=now - 10, **kwargs)
    _observe_probes_and_coverage(store, cfg, now, include_http_logs=(cfg.targets[0].kind == "railway"))

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == expected_status
    assert record["deployment_status"] == expected_dep_status
    assert record["verified_at"] is None
    assert Repairs(cfg, store).enqueue_automatic(now) == []
    store.close()


def test_non_deploy_provider_marks_verification_unknown(tmp_path):
    """Targets without provider deployment links mark verification unknown and never verified."""
    cfg = _config(tmp_path, kind="http")
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 60, pre_deploy_id=None, pre_deploy_sha=None)
    _observe_probes_and_coverage(store, cfg, now, runtime_logs_healthy=None, include_http_logs=False)

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "unknown"
    assert record["deployment_status"] == "unknown"
    assert record["manual_verification_required"] is True
    assert record["verified_at"] is None
    store.close()


@pytest.mark.parametrize("verified_first", [False, True])
def test_fixture_rollback_never_produces_verified_state(tmp_path, verified_first):
    """Acceptance fixture 3: rollback before or after verification invalidates verified recovery."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    # Matching deployment rolls out.
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 60, deployed_at=now - 60
    )
    if verified_first:
        _observe_probes_and_coverage(store, cfg, now - 30)
        (verified,) = VerificationTracker(cfg, store).reconcile(now=now - 30)
        assert verified["status"] == "verified"
    else:
        (awaiting,) = VerificationTracker(cfg, store).reconcile(now=now - 50)
        assert awaiting["status"] == "awaiting_verification"

    # Rollback to the pre-merge revision (or explicit rollback flag).
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-old",
        commit_sha=SHA_OLD,
        now=now,
        deployed_at=now - 300,
        rollback=True,
    )
    _observe_probes_and_coverage(store, cfg, now)
    (rolled,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert rolled["status"] == "rolled_back"
    assert rolled["deployment_status"] == "rolled_back"
    assert rolled["rollback_revision"]["deployment_id"] == "dep-old"
    assert snapshot(cfg)["incidents"][0]["timeline"]["status"] == "rolled_back"
    assert Repairs(cfg, store).enqueue_automatic(now) == []
    store.close()


@pytest.mark.parametrize("mode", ["partial_runtime_logs", "partial_http_logs", "delayed_logs"])
def test_fixture_delayed_or_partial_logs_block_verification(tmp_path, mode):
    """Acceptance fixture 4a: partial or delayed logs never produce a verified state."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 30, deployed_at=now - 30
    )
    _observe_probes_and_coverage(
        store,
        cfg,
        now,
        runtime_logs_healthy=(mode != "partial_runtime_logs"),
        http_logs_healthy=(mode != "partial_http_logs"),
        log_checked=(now - 45 if mode == "delayed_logs" else now),
    )

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "coverage_incomplete"
    assert record["coverage_status"] == ("delayed" if mode == "delayed_logs" else "incomplete")
    assert record["verified_at"] is None
    assert Repairs(cfg, store).enqueue_automatic(now) == []
    store.close()


def test_fixture_quiet_log_stream_alone_requires_manual_verification(tmp_path):
    """Acceptance fixture 4b: quiet logs alone cannot confirm an application error fix."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    incident, _ = _create_merged_repair(
        cfg, store, now=now - 1200, kind="application error", key="log:orders"
    )
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 1000, deployed_at=now - 1000
    )
    _observe_probes_and_coverage(store, cfg, now)
    # Incident resolves via quiet period only.
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 10,
    )
    assert store.incident(incident["ref"])["status"] == "resolved"

    # A delayed log from the old deployment must not falsely mark dep-fix as recurred.
    store.observe(
        Observation(
            "web",
            "log:orders",
            "application error",
            False,
            "Delayed pre-deploy log",
            {
                "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                "deployment_id": "dep-old",
                "timestamp": now - 1100,
            },
            immediate=True,
        ),
        cfg,
        now - 5,
    )
    # Re-quiet so we verify manual_verification_required on quiet stream alone.
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now,
    )
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now, deployed_at=now - 1000
    )
    _observe_probes_and_coverage(store, cfg, now)
    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "manual_verification_required"
    assert record["manual_verification_required"] is True
    assert record["verified_at"] is None
    snap_incidents = snapshot(cfg)["incidents"]
    timeline = next(i["timeline"] for i in snap_incidents if i["ref"] == incident["ref"])
    assert timeline["status"] == "manual_verification_required"
    assert timeline["manual_verification_required"] is True
    assert any(step["key"] == "verification" and step["status"] == "manual" for step in timeline["steps"])
    # The delayed pre-deploy log incident must not be linked as a recurrence of dep-fix.
    delayed_item = next(i for i in snap_incidents if i["ref"] != incident["ref"])
    assert "timeline" not in delayed_item
    store.close()


def test_fixture_stopped_monitor_never_produces_verified_state(tmp_path):
    """Acceptance fixture 5: stopped/stale monitor prevents verified state in tracker and snapshot."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 30, deployed_at=now - 30
    )
    _observe_probes_and_coverage(store, cfg, now - 10)
    # Stop the monitor (stale heartbeat).
    store.set("heartbeat", now - 600)

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "monitor_stopped"
    assert record["verified_at"] is None
    assert snapshot(cfg)["incidents"][0]["timeline"]["status"] == "monitor_stopped"

    # Even if monitor was running earlier and verified, stopping it stops reporting live verified.
    store.set("heartbeat", now)
    (live_record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert live_record["status"] == "verified"
    store.set("heartbeat", now - 600)
    assert snapshot(cfg)["incidents"][0]["timeline"]["status"] == "monitor_stopped"
    store.close()


@pytest.mark.parametrize("failure_mode", ["http_503", "waf_challenge", "deploy_failed"])
def test_fixture_failed_probe_blocks_verification(tmp_path, failure_mode):
    """Acceptance fixture 6: failed or challenged post-deploy probe never produces a verified state."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-fix",
        commit_sha=SHA_MERGED,
        now=now - 20,
        deployed_at=now - 20,
        healthy=(False if failure_mode == "deploy_failed" else True),
        state=("FAILED" if failure_mode == "deploy_failed" else "SUCCESS"),
    )
    _observe_probes_and_coverage(
        store,
        cfg,
        now,
        http_healthy=(False if failure_mode == "http_503" else True),
        http_status=(503 if failure_mode == "http_503" else 200),
        challenged=(failure_mode == "waf_challenge"),
    )

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "probe_failed"
    assert record["verified_at"] is None
    if failure_mode == "http_503":
        assert record["probe_status"] == "failed"
    elif failure_mode == "waf_challenge":
        assert record["probe_status"] == "challenged"
    else:
        assert record["deployment_status"] == "deployment_failed"
    assert Repairs(cfg, store).enqueue_automatic(now) == []
    store.close()


@pytest.mark.parametrize("notification_mode", ["all", "important"])
async def test_fixture_recurrence_after_verified_recovery_links_alerts_once_and_pauses_auto_repair(
    tmp_path, monkeypatch, notification_mode
):
    """Acceptance fixture 7: recurrence after verified recovery links attempts, alerts once, shows
    last known working revision, and pauses duplicate automatic repairs across repeated observations.
    """
    for key, val in {
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_CHAT_ID": "100",
        "TELEGRAM_USER_ID": "1",
    }.items():
        monkeypatch.setenv(key, val)
    cfg = _config(tmp_path)
    cfg.telegram.enabled = True
    cfg.telegram.notifications = notification_mode
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # 1. Earlier baseline healthy revision dep-0 is recorded as a known working revision.
    store.set("heartbeat", now - 500)
    _observe_deployment(
        store, cfg, deployment_id="dep-0", commit_sha=SHA_WORKING, now=now - 500, deployed_at=now - 600
    )
    _observe_probes_and_coverage(store, cfg, now - 500)
    tracker.reconcile(now=now - 500)

    # 2. Failure occurs on dep-1, repair RF-0001 merges and deploys as dep-fix -> verified recovery.
    incident1, job1 = _create_merged_repair(
        cfg, store, now=now - 200, pre_deploy_id="dep-1", pre_deploy_sha=SHA_OLD
    )
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 120, deployed_at=now - 120
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    (verified,) = tracker.reconcile(now=now - 100)
    assert verified["status"] == "verified"
    assert verified["verified_at"] == now - 100
    assert store.incident(incident1["ref"])["status"] == "resolved"
    # Drain earlier alerts (both opened and recovered) from the first incident.
    while pending := store.pending():
        for row in pending:
            store.delivered(row["id"], json.loads(row["payload"]))

    # 3. A newer deployment dep-next rolls out and the SAME failure returns -> OW-0002 opens!
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-next", commit_sha=SHA_NEXT, now=now - 10, deployed_at=now - 10
    )
    _observe_probes_and_coverage(store, cfg, now, http_healthy=False, http_status=503)
    incident2 = store.incidents(status="open")[0]
    assert incident2["ref"] != incident1["ref"]

    (recurred,) = tracker.reconcile(now=now)
    assert recurred["status"] == "recurred"
    assert recurred["verified_at"] == now - 100
    rec = recurred["recurrence"]
    assert rec["incident_ref"] == incident2["ref"]
    assert rec["prior_incident_ref"] == incident1["ref"]
    assert rec["prior_repair_ref"] == job1["id"]
    assert rec["after_verified_recovery"] is True
    assert rec["auto_repair_paused"] is True
    assert rec["failing_revision"]["deployment_id"] == "dep-next"
    # Last known working revision is the previously verified dep-fix!
    assert rec["last_known_working_revision"]["deployment_id"] == "dep-fix"
    assert rec["last_known_working_revision"]["commit_sha"] == SHA_MERGED

    # Deliver Telegram alerts: owner receives EXACTLY ONE recurrence alert with full context.
    sent = []
    async with httpx.AsyncClient() as client:
        bot = Telegram(cfg, store, client, Agent(cfg, store))

        async def capture(message, markup=None):
            sent.append(message)

        monkeypatch.setattr(bot, "send", capture)
        await bot.deliver()
    assert len(sent) == 1
    assert "RECURRED" in sent[0]
    assert job1["id"] in sent[0]
    assert incident1["ref"] in sent[0]
    assert "dep-fix" in sent[0]
    assert "paused" in sent[0].lower()

    # 4. Repeated failure observations and repeated reconciliations never send another alert
    #    and never queue duplicate automatic repairs!
    for offset in range(1, 5):
        _observe_probes_and_coverage(store, cfg, now + offset, http_healthy=False, http_status=503)
        store.set("heartbeat", now + offset)
        tracker.reconcile(now=now + offset)
        assert Repairs(cfg, store).enqueue_automatic(now + offset) == []
    assert store.pending() == []
    assert len(Repairs(cfg, store).list()) == 1

    # 5. Dashboard exposes the linked timeline on OW-0001 and OW-0002 via snapshot & detail API.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(cfg)), base_url="http://localhost"
    ) as client:
        snap = (await client.get("/api/snapshot")).json()
        detail2 = (await client.get(f"/api/incidents/{incident2['ref']}")).json()
    tl2 = detail2["timeline"]
    assert tl2["status"] == "recurred"
    assert tl2["prior_incident_ref"] == incident1["ref"]
    assert tl2["repair_ref"] == job1["id"]
    assert tl2["recurrence"]["after_verified_recovery"] is True
    assert tl2["last_known_working_revision"]["deployment_id"] == "dep-fix"
    assert [step["key"] for step in tl2["steps"]] == [
        "incident",
        "patch",
        "pr",
        "deployment",
        "verification",
        "recurrence",
    ]
    tl1 = next(i["timeline"] for i in snap["incidents"] if i["ref"] == incident1["ref"])
    assert tl1["status"] == "recurred"
    assert tl1["recurrence"]["incident_ref"] == incident2["ref"]
    store.close()


def test_recurrence_on_same_verified_revision_points_to_earlier_working_revision(tmp_path):
    """When the verified revision itself fails again, do not suggest rolling back to the failing revision."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # Earlier working baseline dep-0.
    store.set("heartbeat", now - 500)
    _observe_deployment(
        store, cfg, deployment_id="dep-0", commit_sha=SHA_WORKING, now=now - 500, deployed_at=now - 600
    )
    _observe_probes_and_coverage(store, cfg, now - 500)
    tracker.reconcile(now=now - 500)

    # Break on dep-1 -> fix and verify on dep-fix.
    _create_merged_repair(cfg, store, now=now - 200, pre_deploy_id="dep-1", pre_deploy_sha=SHA_OLD)
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 120, deployed_at=now - 120
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    (verified,) = tracker.reconcile(now=now - 100)
    assert verified["status"] == "verified"

    # Same failure returns on dep-fix itself.
    store.set("heartbeat", now)
    _observe_probes_and_coverage(store, cfg, now, http_healthy=False, http_status=503)
    (recurred,) = tracker.reconcile(now=now)
    assert recurred["status"] == "recurred"
    assert recurred["recurrence"]["failing_revision"]["deployment_id"] == "dep-fix"
    assert recurred["recurrence"]["last_known_working_revision"]["deployment_id"] == "dep-0"
    assert recurred["recurrence"]["last_known_working_revision"]["commit_sha"] == SHA_WORKING
    store.close()


def test_recurring_application_error_pauses_automatic_repairs_while_allowing_manual_review(tmp_path):
    """Repeated errors after a merged repair pause automatic repairs but keep manual fixes possible."""
    cfg = _config(tmp_path, auto_fix=True)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    incident1, job1 = _create_merged_repair(
        cfg, store, now=now - 1200, kind="application error", key="log:orders"
    )
    store.set("heartbeat", now - 1000)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 1050, deployed_at=now - 1050
    )
    _observe_probes_and_coverage(store, cfg, now - 1000)
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 1000,
    )
    (manual,) = tracker.reconcile(now=now - 1000)
    assert manual["status"] == "manual_verification_required"

    # Same actionable TypeError returns twice on the deployed revision (would normally trigger auto_fix!).
    store.set("heartbeat", now)
    _observe_probes_and_coverage(store, cfg, now)
    for offset in (-5, 0):
        store.observe(
            Observation(
                "web",
                "log:orders",
                "application error",
                False,
                "Unhandled exception",
                {
                    "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                    "deployment_id": "dep-fix",
                    "timestamp": now + offset,
                },
                immediate=True,
            ),
            cfg,
            now + offset,
        )
    incident2 = store.incidents(status="open")[0]
    assert incident2["ref"] != incident1["ref"]
    assert incident2["occurrences"] == 2

    (recurred,) = tracker.reconcile(now=now)
    assert recurred["status"] == "recurred"
    assert recurred["recurrence"]["prior_repair_ref"] == job1["id"]
    assert recurred["recurrence"]["auto_repair_paused"] is True

    # Automatic repairs stay paused across repeated calls even with 0 delay and 0 cooldown.
    jobs = Repairs(cfg, store)
    assert jobs.enqueue_automatic(now) == []
    assert jobs.enqueue_automatic(now + 10) == []
    assert len(jobs.list()) == 1

    # Owner can still explicitly request a manual repair after reviewing the recurrence.
    manual_job = jobs.enqueue(incident2["ref"], "owner")
    assert manual_job["requested_by"] == "owner"
    assert manual_job["incident"] == incident2["ref"]
    # And the dashboard keeps OW-0002's new repair separate from RF-0001 while preserving the recurrence link.
    snap = snapshot(cfg)
    tl2 = next(i["timeline"] for i in snap["incidents"] if i["ref"] == incident2["ref"])
    assert tl2["repair_ref"] == manual_job["id"]
    assert tl2["prior_incident_ref"] == incident1["ref"]
    assert tl2["recurrence"]["prior_repair_ref"] == job1["id"]
    store.close()


async def test_target_poll_retries_only_verification_and_never_initializes_schema(
    tmp_path, monkeypatch, transient_writer
):
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    store.set("heartbeat", now)
    _observe_probes_and_coverage(store, cfg, now)
    _observe_deployment(
        store, cfg, deployment_id="candidate", commit_sha=SHA_MERGED, now=now, deployed_at=now - 60
    )
    # Scope must be applied in SQL, before decoding unrelated JSON.
    with store.db as db:
        db.execute("INSERT INTO checks(target,key,evidence) VALUES('other','http','malformed')")
        db.execute("INSERT INTO checks(target,key,evidence) VALUES('web','log:retired','malformed')")
        db.execute("INSERT INTO state VALUES('log-poll:other:http-logs','malformed')")
    calls, statements = [], []

    async def collect(target):
        calls.append(target.id)
        return [], []

    async with httpx.AsyncClient() as client:
        service = Service(cfg, store, client)
        monkeypatch.setattr(service.collector, "collect", collect)
        original = service._confirm_quiet

        def contend(*args):
            original(*args)
            transient_writer(store)

        monkeypatch.setattr(service, "_confirm_quiet", contend)
        store.db.set_trace_callback(statements.append)
        await service.cycle()
        await service.cycle()
        assert calls == ["web"]
        assert service.next_check["web"] > time.monotonic()
    assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == 75
    assert not any("CREATE " in sql.upper() for sql in statements)
    reads = [sql for sql in statements if sql.startswith("SELECT * FROM checks")]
    assert len(reads) > 1
    assert all("WHERE target='web'" in sql for sql in reads)
    tracker = VerificationTracker(cfg, store)
    assert tracker.get("RF-0001")["status"] == "verified"
    assert tracker.reconcile(target_id="removed") == []
    assert not store.db.in_transaction
    store.close()


async def test_busy_verification_after_collection_does_not_create_a_false_incident(
    tmp_path, monkeypatch, caplog
):
    cfg = _config(tmp_path)
    with closing(Store(cfg.data_dir, timeout=0)) as store, closing(Store(cfg.data_dir)) as writer:
        now = time.time()
        _create_merged_repair(cfg, store, now=now - 120)
        store.set("heartbeat", now)
        _observe_probes_and_coverage(store, cfg, now)
        _observe_deployment(
            store, cfg, deployment_id="current", commit_sha=SHA_MERGED, now=now, deployed_at=now - 60
        )
        async with httpx.AsyncClient() as client:
            service = Service(cfg, store, client)
            collect = AsyncMock(return_value=([], []))
            monkeypatch.setattr(service.collector, "collect", collect)
            service.telegram = Mock(deliver=AsyncMock())
            original = service._confirm_quiet

            def lock_after_collection(*args):
                original(*args)
                writer.db.execute("BEGIN IMMEDIATE")

            monkeypatch.setattr(service, "_confirm_quiet", lock_after_collection)
            await service.cycle(all_targets=True)
            assert service.verification_deferred == {"web"}
            assert "verification_deferred" in caplog.text
            # Health opens a different read-only connection while the original writer is still busy.
            health = health_report(cfg)
            warning = next(p for p in health["problems"] if p["check"] == "verification")
            assert warning["status"] == "deferred"
            assert "opswatch check" in health_text(health)
            assert service.telegram.deliver.await_count >= 1
            assert not any(i["kind"] == "monitoring" for i in store.incidents(status="open"))
            assert not store.db.in_transaction
            writer.db.rollback()
            await service._verify_changes()
            assert not service.verification_deferred
            assert all(p["check"] != "verification" for p in health_report(cfg)["problems"])
            assert VerificationTracker(cfg, store).get("RF-0001")["status"] == "verified"
            collect.assert_awaited_once()


@pytest.mark.parametrize("daemon", [True, False])
async def test_global_busy_delay_survives_restart_and_recovers_without_a_new_poll(tmp_path, daemon):
    cfg = _config(tmp_path)
    with closing(Store(cfg.data_dir, timeout=0)) as store, closing(Store(cfg.data_dir)) as writer:
        now = time.time()
        _create_merged_repair(cfg, store, now=now - 120)
        store.set("heartbeat", now)
        _observe_probes_and_coverage(store, cfg, now)
        _observe_deployment(
            store, cfg, deployment_id="current", commit_sha=SHA_MERGED, now=now, deployed_at=now - 60
        )
        async with httpx.AsyncClient() as client:
            service = Service(cfg, store, client)
            service.daemon = daemon
            writer.db.execute("BEGIN IMMEDIATE")
            if daemon:
                with pytest.raises(sqlite3.OperationalError):
                    await service._verify_changes()
            else:
                await service._verify_changes()
            assert not store.db.in_transaction
            writer.db.rollback()
        assert any(p["check"] == "verification" for p in health_report(cfg)["problems"]) is not daemon
        (marker,) = tmp_path.glob("verification-*.pending")
        assert marker.read_bytes() == b""
        assert marker.stat().st_mode & 0o077 == 0
    with closing(Store(cfg.data_dir)) as restarted:
        async with httpx.AsyncClient() as client:
            service = Service(cfg, restarted, client)
            service.collector.collect = AsyncMock()
            await service._verify_changes()
            service.collector.collect.assert_not_awaited()
            assert not marker.exists()
            assert VerificationTracker(cfg, restarted).get("RF-0001")["status"] == "verified"


async def test_global_verification_follows_external_writes_expiry_and_failed_refresh(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    with closing(Store(cfg.data_dir)) as store, closing(Store(cfg.data_dir)) as writer:
        async with httpx.AsyncClient() as client:
            service = Service(cfg, store, client)
            refresh = Mock()
            monkeypatch.setattr(service, "_verify", refresh)
            await service._verify_changes()
            store.set("heartbeat", time.time())
            await service._verify_changes()
            refresh.assert_called_once_with()
            writer.set("external", 1)
            refresh.side_effect = sqlite3.OperationalError("unexpected error")
            with pytest.raises(sqlite3.OperationalError, match="unexpected error"):
                await service._verify_changes()
            refresh.side_effect = None
            await service._verify_changes()
            assert refresh.call_count == 3
            service._next_verification = 0
            await service._verify_changes()
            assert refresh.call_count == 4


def test_upgrade_can_index_merges_with_unreadable_legacy_rows(tmp_path):
    cfg = _config(tmp_path)
    with closing(Store(cfg.data_dir)) as store:
        _create_merged_repair(cfg, store, now=time.time() - 120)
        with store.db as db:
            db.execute("DROP INDEX merged_repair_conditions")
            db.execute(
                "INSERT INTO repair_jobs(incident,repository,status,created,updated,payload) "
                "VALUES('OW-0002','web','merged',1,1,'bad JSON')"
            )
    with closing(Store(cfg.data_dir)) as reopened:
        assert "merged_repair_conditions" in {
            r["name"] for r in reopened.db.execute("PRAGMA index_list(repair_jobs)")
        }
        (valid,) = VerificationTracker(cfg, reopened).reconcile()
        assert valid["repair_ref"] == "RF-0001"


def test_tracker_construction_does_not_commit_its_callers_transaction(tmp_path):
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    store.db.execute("INSERT INTO state VALUES('temporary', '1')")
    assert VerificationTracker(cfg, store).list() == []
    store.db.rollback()
    assert store.get("temporary") is None
    store.close()


async def test_service_check_target_reconciles_verification_end_to_end(tmp_path, monkeypatch):
    """Running a monitor cycle updates deployment verification automatically."""
    cfg = _config(tmp_path, kind="railway", logs=True)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    store.set("heartbeat", now)

    async def fake_cli(argv, **kwargs):
        if argv[1] == "deployment":
            return json.dumps(
                [
                    {
                        "id": "dep-fix",
                        "status": "SUCCESS",
                        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)),
                        "meta": {"commitHash": SHA_MERGED, "repo": "owner/web", "branch": "main"},
                    }
                ]
            )
        return "[]"

    monkeypatch.setattr("opswatch.connectors.run", fake_cli)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        service = Service(cfg, store, client)
        await service.check_target(cfg.targets[0])

    record = VerificationTracker(cfg, store).get("RF-0001")
    assert record["status"] == "verified"
    assert record["matched_deployment"]["deployment_id"] == "dep-fix"
    assert "Timeline" in incident_message(
        {**store.incident("OW-0001"), "timeline": snapshot(cfg)["incidents"][0]["timeline"]}, cfg
    )
    store.close()


async def test_cli_incident_and_repairs_expose_timeline_and_sanitize_secrets(tmp_path, monkeypatch, capsys):
    """CLI commands show timeline and verification status without leaking secrets or mutating permissions."""
    from types import SimpleNamespace

    from opswatch.cli import execute

    monkeypatch.setenv("OPSWATCH_PRIVATE_FIXTURE_TOKEN", "very-secret-token-9999")
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    incident, job = _create_merged_repair(cfg, store, now=now - 60)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-old",
        commit_sha=SHA_OLD,
        now=now,
        deployed_at=now - 300,
    )
    VerificationTracker(cfg, store).reconcile(now=now)
    await execute(SimpleNamespace(command="incident", id=incident["ref"]), cfg, store)
    incident_out = capsys.readouterr().out
    assert "Timeline" in incident_out
    assert "Awaiting deployment" in incident_out
    assert "very-secret-token-9999" not in incident_out

    await execute(SimpleNamespace(command="repairs"), cfg, store)
    repairs_out = capsys.readouterr().out
    assert job["id"] in repairs_out
    assert "Awaiting deployment" in repairs_out
    assert "very-secret-token-9999" not in repairs_out
    store.close()


def test_disabled_target_incident_receives_no_timeline_or_summary(tmp_path):
    """Finding #1: disabled targets must be excluded from both timelines and summaries."""
    from opswatch.verification import load_read_only_timelines

    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    incident, _ = _create_merged_repair(cfg, store, now=now - 60)
    VerificationTracker(cfg, store).reconcile(now=now)
    cfg.targets[0].enabled = False
    timelines, summaries = load_read_only_timelines(store.db, cfg, [incident], now)
    assert timelines == {}
    assert summaries == {}
    store.close()


def test_reviewed_head_deployed_before_merge_never_verifies_merged_repair(tmp_path):
    """Finding #3: distinct merge SHA is required and pre-merge rollouts stay awaiting deployment."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(
        cfg,
        store,
        now=now - 60,
        reviewed_commit=SHA_REVIEWED,
        merge_commit=SHA_MERGED,
    )
    # Only the reviewed head was deployed BEFORE merge, even with green probes.
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-branch",
        commit_sha=SHA_REVIEWED,
        now=now,
        deployed_at=now - 120,
    )
    _observe_probes_and_coverage(store, cfg, now)
    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "awaiting_deployment"
    assert record["verified_at"] is None
    store.close()


def test_staging_target_rejects_production_or_preview_deployment_and_working_history(tmp_path):
    """Findings #5 & #11: non-production targets must reject mismatched provider environments."""
    cfg = _config(tmp_path, kind="vercel")
    cfg.targets[0].environment = "staging"
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    # Provider reports a production or preview rollout with the expected SHA.
    for dep_id, dep_target in [("dep-prod", "production"), ("dep-prev", "preview")]:
        _observe_deployment(
            store,
            cfg,
            deployment_id=dep_id,
            commit_sha=SHA_MERGED,
            now=now,
            deployed_at=now - 30,
            deployment_target=dep_target,
        )
        _observe_probes_and_coverage(store, cfg, now, include_http_logs=False)
        (record,) = VerificationTracker(cfg, store).reconcile(now=now)
        assert record["status"] == "awaiting_deployment"
        assert record["deployment_status"] == "unrelated_deployment"
        assert record["verified_at"] is None
        assert VerificationTracker(cfg, store).working_revisions("web", "staging") == []
    store.close()


def test_explicit_rollback_flag_on_matching_healthy_revision_invalidates_verification(tmp_path):
    """Findings #6 & #13: explicit rollback evidence overrides SHA/deployment confirmation."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    _create_merged_repair(cfg, store, now=now - 120)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-fix",
        commit_sha=SHA_MERGED,
        now=now - 30,
        deployed_at=now - 30,
    )
    _observe_probes_and_coverage(store, cfg, now - 20)
    (verified,) = VerificationTracker(cfg, store).reconcile(now=now - 20)
    assert verified["status"] == "verified"

    # Same healthy revision flagged as rolled back must invalidate recovery.
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-fix",
        commit_sha=SHA_MERGED,
        now=now,
        deployed_at=now - 30,
        healthy=True,
        rollback=True,
    )
    _observe_probes_and_coverage(store, cfg, now)
    (rolled,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert rolled["status"] == "rolled_back"
    assert rolled["deployment_status"] == "rolled_back"
    store.close()


def test_rollback_and_failed_successor_never_restore_or_claim_verified_health(tmp_path):
    """Finding #7: rollback stays invalidated across unrelated rollouts; failed rollouts stay unverified."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # Case A: verified -> failed unrelated rollout B must NOT claim verified/healthy successor.
    _create_merged_repair(cfg, store, now=now - 200)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 120, deployed_at=now - 120
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    assert tracker.reconcile(now=now - 100)[0]["status"] == "verified"

    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-failed-b",
        commit_sha=SHA_NEXT,
        now=now - 50,
        deployed_at=now - 50,
        healthy=False,
        state="FAILED",
    )
    _observe_probes_and_coverage(store, cfg, now - 50)
    failed_successor = tracker.reconcile(now=now - 50)[0]
    assert failed_successor["status"] == "probe_failed"
    assert failed_successor["deployment_status"] == "deployment_failed"

    # Case B: rollback -> unrelated newer rollout B (even failed or healthy) must stay rolled_back.
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-old",
        commit_sha=SHA_OLD,
        now=now - 30,
        deployed_at=now - 300,
        rollback=True,
    )
    assert tracker.reconcile(now=now - 30)[0]["status"] == "rolled_back"
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-unrelated-c",
        commit_sha=SHA_UNRELATED,
        now=now,
        deployed_at=now - 10,
        healthy=False,
        state="FAILED",
    )
    _observe_probes_and_coverage(store, cfg, now)
    after_rb = tracker.reconcile(now=now)[0]
    assert after_rb["status"] == "rolled_back"
    store.close()


def test_recurrence_preserves_original_failing_revision_after_later_recovery_rollout(tmp_path):
    """Finding #8: resolving a recurrence on revision B must keep revision A as its failing revision."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _create_merged_repair(cfg, store, now=now - 300)
    store.set("heartbeat", now - 200)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 220, deployed_at=now - 220
    )
    _observe_probes_and_coverage(store, cfg, now - 200)
    assert tracker.reconcile(now=now - 200)[0]["status"] == "verified"

    # Recurrence detected on dep-fail-a (incident evidence carries no deployment_id).
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-fail-a", commit_sha=SHA_NEXT, now=now - 110, deployed_at=now - 110
    )
    _observe_probes_and_coverage(store, cfg, now - 100, http_healthy=False, http_status=503)
    rec1 = tracker.reconcile(now=now - 100)[0]
    assert rec1["status"] == "recurred"
    assert rec1["recurrence"]["failing_revision"]["deployment_id"] == "dep-fail-a"

    # Later rollout dep-recover-b resolves the incident; failing_revision must stay dep-fail-a!
    store.set("heartbeat", now)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-recover-b",
        commit_sha=SHA_UNRELATED,
        now=now - 10,
        deployed_at=now - 10,
    )
    _observe_probes_and_coverage(store, cfg, now, http_healthy=True, http_status=200)
    rec2 = tracker.reconcile(now=now)[0]
    assert rec2["status"] == "recurred"
    assert rec2["recurrence"]["failing_revision"]["deployment_id"] == "dep-fail-a"
    store.close()


def test_cleared_recurrence_pause_allows_automatic_repair_only_on_a_new_release(tmp_path):
    """Findings #2, #9, #12: paused recurrence blocks; after owner review, a new release can queue."""
    cfg = _config(tmp_path, auto_fix=True)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _, job1 = _create_merged_repair(cfg, store, now=now - 1200, kind="application error", key="log:orders")
    store.set("heartbeat", now - 1000)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 1050, deployed_at=now - 1050
    )
    _observe_probes_and_coverage(store, cfg, now - 1000)
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 1000,
    )
    assert tracker.reconcile(now=now - 1000)[0]["status"] == "manual_verification_required"

    # Recurrence on dep-fix pauses automatic repairs, even after a new release dep-next rolls out.
    later = time.time() + 1
    store.set("heartbeat", later - 20)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=later - 20, deployed_at=now - 1050
    )
    _observe_probes_and_coverage(store, cfg, later - 20)
    for offset in (-25, -20):
        store.observe(
            Observation(
                "web",
                "log:orders",
                "application error",
                False,
                "Unhandled exception",
                {
                    "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                    "deployment_id": "dep-fix",
                    "timestamp": later + offset,
                },
                immediate=True,
            ),
            cfg,
            later + offset,
        )
    assert tracker.reconcile(now=later - 20)[0]["status"] == "recurred"
    jobs = Repairs(cfg, store)
    assert jobs.enqueue_automatic(later - 20) == []

    # Even when a new release dep-next rolls out, unreviewed recurrence stays paused.
    store.set("heartbeat", later)
    _observe_deployment(
        store, cfg, deployment_id="dep-next", commit_sha=SHA_NEXT, now=later, deployed_at=later - 5
    )
    store.observe(
        Observation(
            "web",
            "log:orders",
            "application error",
            False,
            "Unhandled exception",
            {
                "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                "deployment_id": "dep-next",
                "timestamp": later,
            },
            immediate=True,
        ),
        cfg,
        later,
    )
    assert jobs.enqueue_automatic(later) == []

    # Once owner clears the recurrence pause after review, the new release dep-next can queue.
    tracker.clear_recurrence_pause(job1["id"])
    queued = jobs.enqueue_automatic(later)
    assert len(queued) == 1
    assert queued[0]["incident"] == "OW-0002"
    store.close()


def test_single_incident_read_stays_bounded_with_unrelated_jobs_and_resolved_history(tmp_path):
    """Finding #16: single-incident timeline read scopes queries instead of scanning all history."""
    from opswatch.verification import load_read_only_timelines

    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    incident, _ = _create_merged_repair(cfg, store, now=now - 120)
    # Seed many resolved historical incidents on the same key and unrelated merged jobs.
    with store.db:
        store.db.executemany(
            "INSERT INTO incidents (target,key,kind,severity,title,evidence,status,opened,updated) "
            "VALUES ('web','http','availability','warning','Old','{}','resolved',?,?)",
            [(now - 100 + i, now - 100 + i) for i in range(1, 51)],
        )
        store.db.executemany(
            "INSERT INTO repair_jobs (incident,repository,status,created,updated,payload) "
            "VALUES (?,'web','merged',?,?,?)",
            [
                (
                    f"OW-{500 + i:04d}",
                    now - 50,
                    now - 50,
                    json.dumps({"evidence": {"target": "other-service", "key": f"log:{i}"}}),
                )
                for i in range(30)
            ],
        )
    timelines, summaries = load_read_only_timelines(store.db, cfg, [incident], now, include_summaries=False)
    assert incident["ref"] in timelines
    assert summaries == {}
    store.close()


def test_reconfigured_target_environment_cannot_verify_or_trigger_recurrence(tmp_path):
    """Switching a target ID between production and staging rejects mismatched verification and recurrence."""
    from opswatch.verification import load_read_only_timelines

    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()

    # Production repair created while target is configured for production.
    prod_inc, prod_job = _create_merged_repair(cfg, store, now=now - 120)

    # Reconfigure the same target ID to staging and deploy the same SHA with green staging checks.
    cfg.targets[0].environment = "staging"
    store.set("heartbeat", now)
    store.observe(
        Observation(
            "web",
            "deployment",
            "deployment",
            True,
            "Deploy SUCCESS",
            {
                "status": "SUCCESS",
                "deployment_id": "dep-stg-match",
                "commit_sha": SHA_MERGED,
                "repository": "owner/web",
                "environment": "staging",
                "deployed_at": now - 30,
            },
        ),
        cfg,
        now,
    )
    _observe_probes_and_coverage(store, cfg, now)

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["environment"] == "production"
    assert record["environment_id"] == "production"
    assert record["status"] == "unknown"
    assert record["verified_at"] is None
    assert VerificationTracker(cfg, store).working_revisions("web", "production") == []
    assert [
        r["deployment_id"] for r in VerificationTracker(cfg, store).working_revisions("web", "staging")
    ] == ["dep-stg-match"]

    # Now create a staging repair, resolve it, then switch back to production and open a production failure.
    stg_inc, stg_job = _create_merged_repair(
        cfg, store, now=now - 60, key="log:orders", kind="application error"
    )
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 50,
    )
    cfg.targets[0].environment = "production"
    store.set("heartbeat", now + 10)
    _observe_deployment(
        store, cfg, deployment_id="dep-prod-live", commit_sha=SHA_NEXT, now=now + 10, deployed_at=now + 5
    )
    for offset in (6, 10):
        store.observe(
            Observation(
                "web",
                "log:orders",
                "application error",
                False,
                "Unhandled exception",
                {
                    "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                    "deployment_id": "dep-prod-live",
                    "timestamp": now + offset,
                },
                immediate=True,
            ),
            cfg,
            now + offset,
        )
    prod_failure = next(i for i in store.incidents(status="open") if i["key"] == "log:orders")
    assert prod_failure["ref"] != stg_inc["ref"]

    # Reconcile and read-only timelines must NOT link the production failure to the staging merge.
    reconciled = {r["repair_ref"]: r for r in VerificationTracker(cfg, store).reconcile(now=now + 10)}
    assert reconciled[stg_job["id"]]["status"] == "unknown"
    assert reconciled[stg_job["id"]]["recurrence"] is None
    assert reconciled[prod_job["id"]]["repair_ref"] == prod_job["id"]

    timelines, _ = load_read_only_timelines(store.db, cfg, [prod_failure], now + 10, include_summaries=False)
    assert prod_failure["ref"] not in timelines

    # Production failure is NOT paused by the staging merge and can queue its own automatic repair.
    queued = Repairs(cfg, store).enqueue_automatic(now + 10)
    assert [job["incident"] for job in queued] == [prod_failure["ref"]]
    store.close()


def test_newer_staging_merge_does_not_unpause_production_recurrence(tmp_path):
    """Environment filtering must happen before selecting the latest merged repair in _recurrence_paused."""
    cfg = _config(tmp_path, auto_fix=True)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # 1. Production repair merges and hits an unreviewed recurrence on dep-fix.
    prod_inc, prod_job = _create_merged_repair(
        cfg, store, now=now - 300, kind="application error", key="log:orders"
    )
    store.set("heartbeat", now - 200)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 220, deployed_at=now - 220
    )
    _observe_probes_and_coverage(store, cfg, now - 200)
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 200,
    )
    assert tracker.reconcile(now=now - 200)[0]["status"] == "manual_verification_required"

    # Trigger production recurrence on dep-next (so _already_attempted sees a new release).
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-next", commit_sha=SHA_NEXT, now=now - 110, deployed_at=now - 110
    )
    for offset in (-105, -100):
        store.observe(
            Observation(
                "web",
                "log:orders",
                "application error",
                False,
                "Unhandled exception",
                {
                    "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                    "deployment_id": "dep-next",
                    "timestamp": now + offset,
                },
                immediate=True,
            ),
            cfg,
            now + offset,
        )
    prod_rec_inc = store.incidents(status="open")[0]
    assert prod_rec_inc["ref"] != prod_inc["ref"]
    assert tracker.reconcile(now=now - 100)[0]["status"] == "recurred"

    # 2. Seed a NEWER merged repair for the SAME target & key in STAGING.
    cfg.targets[0].environment = "staging"
    stg_inc, stg_job = _create_merged_repair(
        cfg, store, now=now - 50, kind="application error", key="log:orders"
    )
    assert stg_job["id"] > prod_job["id"]
    assert stg_inc["ref"] != prod_inc["ref"]

    # 3. Switch back to production: production must STILL stay paused by prod_job!
    cfg.targets[0].environment = "production"
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-next", commit_sha=SHA_NEXT, now=now, deployed_at=now - 110
    )
    assert Repairs(cfg, store).enqueue_automatic(now) == []
    store.close()


def test_matching_sha_without_deployed_at_sampled_before_merge_cannot_verify(tmp_path):
    """Pre-merge deployment readings without deployed_at never confirm rollout or admit old probes."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()

    # Merge occurs at now - 10, with independent merged_head confirming reviewed commit merged unchanged.
    incident, _ = _create_merged_repair(
        cfg,
        store,
        now=now - 10,
        merge_commit=None,
        reviewed_commit=SHA_REVIEWED,
        merged_head=SHA_REVIEWED,
    )
    # All samples are fresh (within 60s interval) but taken BEFORE merged_at (now - 10),
    # and the deployment check omits deployed_at!
    store.set("heartbeat", now)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-pre",
        commit_sha=SHA_REVIEWED,
        now=now - 20,
        deployed_at=None,
    )
    _observe_probes_and_coverage(store, cfg, now - 15)
    assert store.incident(incident["ref"])["status"] == "resolved"

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "awaiting_deployment"
    assert record["deployment_status"] == "awaiting_deployment"
    assert record["matched_deployment"] is None
    assert record["verified_at"] is None
    store.close()


def test_healthy_successor_after_verified_deploy_requires_fresh_checks_after_successor_rollout(tmp_path):
    """Successor B stays pending until B has fresh checks, while preserving A's historical verification."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _create_merged_repair(cfg, store, now=now - 200)
    store.set("heartbeat", now - 30)
    _observe_deployment(
        store, cfg, deployment_id="dep-a", commit_sha=SHA_MERGED, now=now - 40, deployed_at=now - 40
    )
    _observe_probes_and_coverage(store, cfg, now - 30)
    (verified_a,) = tracker.reconcile(now=now - 30)
    assert verified_a["status"] == "verified"
    assert verified_a["verified_at"] == now - 30
    assert verified_a["verified_revision"]["deployment_id"] == "dep-a"

    # Successor B deploys at now - 10, AFTER the last probe & log samples at now - 30 (still within 60s!).
    store.set("heartbeat", now)
    _observe_deployment(store, cfg, deployment_id="dep-b", commit_sha=SHA_NEXT, now=now, deployed_at=now - 10)
    (pending_b,) = tracker.reconcile(now=now)
    assert pending_b["status"] == "awaiting_verification"
    assert pending_b["probe_status"] == "pending"
    assert pending_b["coverage_status"] == "delayed"
    # A's historical verification stays intact!
    assert pending_b["verified_at"] == now - 30
    assert pending_b["verified_revision"]["deployment_id"] == "dep-a"

    # Once fresh probes and log coverage arrive AFTER B's rollout, verification confirms B is healthy.
    _observe_probes_and_coverage(store, cfg, now)
    (verified_b,) = tracker.reconcile(now=now)
    assert verified_b["status"] == "verified"
    assert verified_b["verified_at"] == now - 30
    assert "dep-b" in verified_b["summary"]
    store.close()


def test_delayed_pre_merge_log_ingested_after_merge_causes_no_recurrence_or_pause(tmp_path):
    """Before a deployment matches, a delayed log with a pre-merge event timestamp must not recur or pause."""
    cfg = _config(tmp_path, auto_fix=True)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    incident1, _ = _create_merged_repair(
        cfg, store, now=now - 100, kind="application error", key="log:orders"
    )
    # Mark incident1 quiet before merge, still awaiting deployment.
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 110,
    )
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-old", commit_sha=SHA_OLD, now=now, deployed_at=now - 300
    )
    # Ingest a delayed log event whose actual event timestamp was BEFORE merge (now - 150 < now - 100).
    store.observe(
        Observation(
            "web",
            "log:orders",
            "application error",
            False,
            "Unhandled exception",
            {
                "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                "timestamp": now - 150,
                "timestamp_estimated": False,
            },
            immediate=True,
        ),
        cfg,
        now,
    )
    delayed_inc = store.incidents(status="open")[0]
    assert delayed_inc["ref"] != incident1["ref"]

    (record,) = tracker.reconcile(now=now)
    assert record["status"] == "awaiting_deployment"
    assert record["recurrence"] is None
    assert tracker.auto_repair_paused(delayed_inc) is None
    assert Repairs(cfg, store)._recurrence_paused(delayed_inc) is False
    # No recurrence alert queued.
    assert not any(json.loads(row["payload"]).get("event") == "recurred" for row in store.pending())
    store.close()


def test_healthy_probe_with_challenge_mitigation_stays_unverified(tmp_path):
    """An explicit security challenge must stay inconclusive even if the probe row has healthy=1."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()

    _create_merged_repair(cfg, store, now=now - 120)
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 20, deployed_at=now - 20
    )
    _observe_probes_and_coverage(store, cfg, now)
    # Overwrite HTTP probe row so it is simultaneously healthy=1 AND flagged with mitigation='challenge'.
    store.observe(
        Observation(
            "web",
            "http",
            "availability",
            True,
            "Reachable behind challenge",
            {"url": "https://app.example.com/health", "http_status": 200, "mitigation": "challenge"},
        ),
        cfg,
        now,
    )
    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["probe_status"] == "challenged"
    assert record["status"] == "probe_failed"
    assert record["verified_at"] is None
    store.close()


def test_distinct_long_provider_environment_ids_keep_isolated_working_histories(tmp_path):
    """Two distinct long provider environment IDs without display names must never collapse to production."""
    env_a = "11111111-1111-1111-1111-111111111111"
    env_b = "22222222-2222-2222-2222-222222222222"
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    cfg.targets[0].environment = env_a
    cfg.targets[0].environment_name = None
    store.set("heartbeat", now - 30)
    store.observe(
        Observation(
            "web",
            "deployment",
            "deployment",
            True,
            "Deploy SUCCESS",
            {
                "status": "SUCCESS",
                "deployment_id": "dep-env-a",
                "commit_sha": SHA_WORKING,
                "repository": "owner/web",
                "environment": env_a,
                "deployed_at": now - 60,
            },
        ),
        cfg,
        now - 30,
    )
    _observe_probes_and_coverage(store, cfg, now - 30)
    tracker.reconcile(now=now - 30)

    cfg.targets[0].environment = env_b
    store.set("heartbeat", now)
    store.observe(
        Observation(
            "web",
            "deployment",
            "deployment",
            True,
            "Deploy SUCCESS",
            {
                "status": "SUCCESS",
                "deployment_id": "dep-env-b",
                "commit_sha": SHA_NEXT,
                "repository": "owner/web",
                "environment": env_b,
                "deployed_at": now - 10,
            },
        ),
        cfg,
        now,
    )
    _observe_probes_and_coverage(store, cfg, now)
    tracker.reconcile(now=now)

    assert [r["deployment_id"] for r in tracker.working_revisions("web", env_a)] == ["dep-env-a"]
    assert [r["deployment_id"] for r in tracker.working_revisions("web", env_b)] == ["dep-env-b"]
    assert tracker.working_revisions("web", "production") == []
    store.close()


def test_missing_or_invalid_log_checkpoint_marks_coverage_incomplete(tmp_path):
    """Healthy log collector rows without a valid post-deployment checkpoint must never confirm coverage."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()

    _create_merged_repair(cfg, store, now=now - 120)
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 20, deployed_at=now - 20
    )
    _observe_probes_and_coverage(store, cfg, now)

    # Delete one required stream checkpoint while keeping all check rows healthy and fresh.
    with store.db:
        store.db.execute("DELETE FROM state WHERE name='log-poll:web:http-logs'")

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["coverage_status"] == "delayed"
    assert record["status"] == "coverage_incomplete"
    assert record["verified_at"] is None

    # Invalid (non-numeric) checkpoint must also keep coverage incomplete.
    store.set("log-poll:web:http-logs", "invalid")
    (invalid_rec,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert invalid_rec["coverage_status"] == "delayed"
    assert invalid_rec["status"] == "coverage_incomplete"
    store.close()


def test_summary_reads_bound_evaluation_and_batch_incident_fetches(tmp_path, monkeypatch):
    """Requesting a fixed page evaluates only requested repairs and relevant predecessors, not all history."""
    from opswatch import verification

    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    visible_inc, visible_job = _create_merged_repair(cfg, store, now=now - 120)

    # Seed 40 unrelated historical merged repairs and incidents on the same enabled target.
    with store.db:
        for i in range(1, 41):
            cur = store.db.execute(
                "INSERT INTO incidents (target,key,kind,severity,title,evidence,status,opened,updated) "
                "VALUES ('web',?,'application error','warning','Old','{}','resolved',?,?)",
                (f"log:hist-{i}", now - 500 + i, now - 500 + i),
            )
            inc_ref = f"OW-{cur.lastrowid:04d}"
            store.db.execute(
                "INSERT INTO repair_jobs (incident,repository,status,created,updated,payload) "
                "VALUES (?,'web','merged',?,?,?)",
                (
                    inc_ref,
                    now - 400 + i,
                    now - 400 + i,
                    json.dumps(
                        {
                            "evidence": {
                                "id": cur.lastrowid,
                                "ref": inc_ref,
                                "target": "web",
                                "key": f"log:hist-{i}",
                                "kind": "application error",
                            },
                            "context": {
                                "target": {
                                    "id": "web",
                                    "environment": "production",
                                    "environment_id": "production",
                                }
                            },
                            "destination": ["owner/web", "main"],
                            "merge_commit_sha": SHA_MERGED,
                            "merged_at": now - 400 + i,
                        }
                    ),
                ),
            )

    evaluated = []
    original_eval = verification.evaluate_verification

    def spy_eval(job, *args, **kwargs):
        evaluated.append(job["id"])
        return original_eval(job, *args, **kwargs)

    monkeypatch.setattr(verification, "evaluate_verification", spy_eval)
    timelines, summaries = verification.load_read_only_timelines(
        store.db,
        cfg,
        [visible_inc],
        now,
        repair_ids=[visible_job["id"]],
    )
    assert visible_inc["ref"] in timelines
    assert set(summaries) == {visible_job["id"]}
    assert evaluated == [visible_job["id"]]
    store.close()


def test_out_of_order_merges_rank_by_merge_time_for_recurrence_and_pause(tmp_path):
    """If a lower-ID PR merges after a higher-ID PR, the later merge governs recurrence and pause."""
    from opswatch.verification import load_read_only_timelines

    cfg = _config(tmp_path, auto_fix=True)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # Create RF-0001 first (open PR) and RF-0002 second (merged EARLIER at now - 300).
    inc1, job1 = _create_merged_repair(cfg, store, now=now - 400, kind="application error", key="log:orders")
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 350,
    )
    inc2, job2 = _create_merged_repair(cfg, store, now=now - 300, kind="application error", key="log:orders")
    store.observe(
        Observation("web", "log:orders", "application error", True, "Quiet", {"quiet_seconds": 900}),
        cfg,
        now - 250,
    )
    assert job2["id"] > job1["id"]

    # Reverse merge order: RF-0002 merged at now - 300 (earlier), RF-0001 merged at now - 100 (LATER!).
    for jid, merged_at, sha in ((job2["id"], now - 300, SHA_OLD), (job1["id"], now - 100, SHA_MERGED)):
        num = int(jid[3:])
        row = store.db.execute("SELECT payload FROM repair_jobs WHERE id=?", (num,)).fetchone()
        payload = json.loads(row["payload"])
        payload["merged_at"] = merged_at
        payload["merge_commit_sha"] = sha
        with store.db:
            store.db.execute(
                "UPDATE repair_jobs SET updated=?, payload=? WHERE id=?",
                (merged_at, json.dumps(payload), num),
            )

    # Seed an older paused recurrence on RF-0002, then open a fresh failure after RF-0001 merged.
    store.set("heartbeat", now - 200)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 80, deployed_at=now - 80
    )
    _observe_probes_and_coverage(store, cfg, now - 70)
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-next", commit_sha=SHA_NEXT, now=now - 10, deployed_at=now - 10
    )
    for offset in (-5, 0):
        store.observe(
            Observation(
                "web",
                "log:orders",
                "application error",
                False,
                "Unhandled exception",
                {
                    "message": "TypeError: Cannot read properties of undefined at src/orders.ts:42",
                    "deployment_id": "dep-next",
                    "timestamp": now + offset,
                },
                immediate=True,
            ),
            cfg,
            now + offset,
        )
    inc3 = store.incidents(status="open")[0]
    assert inc3["ref"] not in {inc1["ref"], inc2["ref"]}

    records = {r["repair_ref"]: r for r in tracker.reconcile(now=now)}
    # Later merge RF-0001 (lower ID!) owns the recurrence and alert, NOT higher-ID RF-0002.
    assert records[job1["id"]]["status"] == "recurred"
    assert records[job1["id"]]["recurrence"]["incident_ref"] == inc3["ref"]
    assert records[job2["id"]]["recurrence"] is None

    timelines, _ = load_read_only_timelines(store.db, cfg, [inc3], now, include_summaries=False)
    assert timelines[inc3["ref"]]["repair_ref"] == job1["id"]

    # Mark older higher-ID RF-0002 as having a paused recurrence, then clear RF-0001's pause.
    rec2 = tracker.get(job2["id"])
    rec2["status"] = "recurred"
    rec2["recurrence"] = {
        "incident_ref": inc2["ref"],
        "prior_incident_ref": inc2["ref"],
        "prior_repair_ref": job2["id"],
        "auto_repair_paused": True,
    }
    with store.db:
        store.db.execute(
            "UPDATE repair_verifications SET status='recurred', payload=? WHERE repair_id=?",
            (json.dumps(rec2), job2["id"]),
        )
    assert Repairs(cfg, store)._recurrence_paused(inc3) is True
    tracker.clear_recurrence_pause(job1["id"])
    assert Repairs(cfg, store)._recurrence_paused(inc3) is False
    store.close()


def test_default_production_overridden_by_staging_name_rejects_production_rollout(tmp_path):
    """Default environment='production' overridden by environment_name='staging' rejects prod rollouts."""
    cfg = _config(tmp_path)
    cfg.targets[0].environment = "production"
    cfg.targets[0].environment_name = "staging"
    store = Store(cfg.data_dir)
    now = time.time()

    _create_merged_repair(cfg, store, now=now - 120)
    store.set("heartbeat", now)
    store.observe(
        Observation(
            "web",
            "deployment",
            "deployment",
            True,
            "Deploy SUCCESS",
            {
                "status": "SUCCESS",
                "deployment_id": "dep-prod-only",
                "commit_sha": SHA_MERGED,
                "repository": "owner/web",
                "environment": "production",
                "deployment_target": "production",
                "deployed_at": now - 30,
            },
        ),
        cfg,
        now,
    )
    _observe_probes_and_coverage(store, cfg, now)

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["environment_id"] == "staging"
    assert record["status"] == "awaiting_deployment"
    assert record["deployment_status"] == "unrelated_deployment"
    assert record["verified_at"] is None
    assert VerificationTracker(cfg, store).working_revisions("web", "staging") == []
    store.close()


def test_cloud_compaction_protects_missing_and_null_verification_ahead_of_verified(tmp_path, monkeypatch):
    """Cloud compaction keeps merged repairs with omitted or null verification ahead of verified history."""
    from opswatch import cloud_bridge

    cfg = _config(tmp_path)
    filler = "x" * 600
    repairs = [
        {"id": "RF-0001", "incident": "OW-0001", "status": "merged", "summary": filler, "updated": 1},
        {
            "id": "RF-0002",
            "incident": "OW-0002",
            "status": "merged",
            "summary": filler,
            "updated": 2,
            "verification": None,
        },
        *[
            {
                "id": f"RF-{i:04d}",
                "incident": f"OW-{i:04d}",
                "status": "merged",
                "summary": filler,
                "updated": 100 + i,
                "verification": {"status": "verified", "label": "Verified recovery", "summary": filler},
            }
            for i in range(3, 50)
        ],
    ]
    base_snapshot = {
        "generated_at": time.time(),
        "timezone": "UTC",
        "monitor": {"status": "running", "last_cycle": time.time()},
        "summary": {"total": 0, "healthy": 0, "attention": 0, "unknown": 0, "open_incidents": 0},
        "services": [],
        "projects": [],
        "incidents": [],
        "queries": [],
        "repairs": repairs,
    }
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda _cfg: json.loads(json.dumps(base_snapshot)))
    monkeypatch.setattr(cloud_bridge, "REQUEST_LIMIT", 24000)

    compacted = cloud_bridge.relay_snapshot(cfg)
    assert compacted is not None
    kept_ids = {job["id"] for job in compacted["repairs"]}
    assert "RF-0001" in kept_ids
    assert "RF-0002" in kept_ids
    assert len(compacted["repairs"]) < len(repairs)


def test_out_of_scope_rollback_does_not_invalidate_production_verification(tmp_path):
    """Preview or unrelated-repo rollouts leave rolled_back_at unset after production verification."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _create_merged_repair(cfg, store, now=now - 120)
    store.set("heartbeat", now - 30)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 40, deployed_at=now - 40
    )
    _observe_probes_and_coverage(store, cfg, now - 30)
    assert tracker.reconcile(now=now - 30)[0]["status"] == "verified"

    # Explicit rollback on preview target leaves rolled_back_at unset.
    store.set("heartbeat", now)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-preview-rb",
        commit_sha=SHA_OLD,
        now=now,
        deployed_at=now - 200,
        rollback=True,
        deployment_target="preview",
    )
    preview_rec = tracker.reconcile(now=now)[0]
    assert preview_rec["rolled_back_at"] is None
    assert preview_rec["status"] != "rolled_back"

    # Explicit rollback from unrelated repository also leaves rolled_back_at unset.
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-other-repo-rb",
        commit_sha=SHA_OLD,
        repository="other/repo",
        now=now,
        deployed_at=now - 200,
        rollback=True,
    )
    other_repo_rec = tracker.reconcile(now=now)[0]
    assert other_repo_rec["rolled_back_at"] is None
    assert other_repo_rec["status"] != "rolled_back"
    store.close()


def test_stale_post_deployment_log_checkpoint_marks_coverage_incomplete(tmp_path):
    """A day-old post-rollout log checkpoint with refreshed healthy check rows stays incomplete."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    day = 86400

    _create_merged_repair(cfg, store, now=now - 2 * day)
    store.set("heartbeat", now)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-fix",
        commit_sha=SHA_MERGED,
        now=now,
        deployed_at=now - 2 * day + 60,
    )
    _observe_probes_and_coverage(store, cfg, now)
    # Overwrite runtime-logs checkpoint to be after deployment (1 day ago) but stale relative to now.
    store.set("log-poll:web:runtime-logs", now - day)

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["coverage_status"] == "delayed"
    assert record["status"] == "coverage_incomplete"
    assert record["verified_at"] is None
    store.close()


def test_working_revision_without_deployed_at_requires_checks_after_first_observation(tmp_path):
    """Switching deployment IDs without deployed_at must not qualify an untested build from earlier checks."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # Healthy baseline dep-old checked at now - 20.
    store.set("heartbeat", now - 20)
    _observe_deployment(
        store, cfg, deployment_id="dep-old", commit_sha=SHA_WORKING, now=now - 20, deployed_at=None
    )
    _observe_probes_and_coverage(store, cfg, now - 20)
    tracker.reconcile(now=now - 20)
    assert [r["deployment_id"] for r in tracker.working_revisions("web", "production")] == ["dep-old"]

    # Switch to dep-new at now with NO deployed_at and NO new probes/logs yet (old checks are still fresh!).
    store.set("heartbeat", now)
    _observe_deployment(store, cfg, deployment_id="dep-new", commit_sha=SHA_NEXT, now=now, deployed_at=None)
    tracker.reconcile(now=now)
    assert [r["deployment_id"] for r in tracker.working_revisions("web", "production")] == ["dep-old"]

    # Once new probes and coverage arrive AFTER first observation of dep-new, dep-new qualifies.
    store.set("heartbeat", now + 10)
    _observe_deployment(
        store, cfg, deployment_id="dep-new", commit_sha=SHA_NEXT, now=now + 10, deployed_at=None
    )
    _observe_probes_and_coverage(store, cfg, now + 10)
    tracker.reconcile(now=now + 10)
    assert tracker.working_revisions("web", "production")[0]["deployment_id"] == "dep-new"
    store.close()


def test_delayed_failure_naming_matched_deployment_identifies_and_excludes_matched_build(tmp_path):
    """With A matched and B active, a recurrence naming A attributes failure to A and excludes A."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # Baseline working dep-0.
    store.set("heartbeat", now - 500)
    _observe_deployment(
        store, cfg, deployment_id="dep-0", commit_sha=SHA_WORKING, now=now - 500, deployed_at=now - 600
    )
    _observe_probes_and_coverage(store, cfg, now - 500)
    tracker.reconcile(now=now - 500)

    # Verify repair on dep-a.
    _create_merged_repair(cfg, store, now=now - 200, pre_deploy_id="dep-1", pre_deploy_sha=SHA_OLD)
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-a", commit_sha=SHA_MERGED, now=now - 120, deployed_at=now - 120
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    assert tracker.reconcile(now=now - 100)[0]["status"] == "verified"

    # Roll out newer dep-b, then receive a failure explicitly naming dep-a!
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-b", commit_sha=SHA_NEXT, now=now - 10, deployed_at=now - 10
    )
    store.observe(
        Observation(
            "web",
            "http",
            "availability",
            False,
            "HTTP 503 on dep-a",
            {"http_status": 503, "deployment_id": "dep-a", "timestamp": now - 5},
            immediate=True,
        ),
        cfg,
        now,
    )
    (recurred,) = tracker.reconcile(now=now)
    assert recurred["status"] == "recurred"
    rec = recurred["recurrence"]
    assert rec["failing_revision"]["deployment_id"] == "dep-a"
    assert rec["failing_revision"]["commit_sha"] == SHA_MERGED
    # dep-a is excluded from last_known_working_revision, falling back to dep-0!
    assert rec["last_known_working_revision"]["deployment_id"] == "dep-0"
    store.close()


def test_healthy_successor_with_disabled_http_probing_requires_manual_verification(tmp_path):
    """After verifying A, disabling HTTP probing and deploying B requires manual verification for B."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _create_merged_repair(cfg, store, now=now - 200)
    store.set("heartbeat", now - 60)
    _observe_deployment(
        store, cfg, deployment_id="dep-a", commit_sha=SHA_MERGED, now=now - 80, deployed_at=now - 80
    )
    _observe_probes_and_coverage(store, cfg, now - 60)
    assert tracker.reconcile(now=now - 60)[0]["status"] == "verified"

    # Disable HTTP probing and deploy healthy successor B with fresh coverage.
    cfg.targets[0].url = None
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-b", commit_sha=SHA_NEXT, now=now - 10, deployed_at=now - 10
    )
    _observe_probes_and_coverage(store, cfg, now)
    (record,) = tracker.reconcile(now=now)
    assert record["probe_status"] == "not_applicable"
    assert record["status"] == "manual_verification_required"
    assert record["manual_verification_required"] is True
    assert record["verified_at"] == now - 60
    store.close()


def test_reactivating_rolled_back_revision_waits_for_post_reactivation_checks(tmp_path):
    """Reactivating a rolled-back revision with its original deployed_at must wait for new checks."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _create_merged_repair(cfg, store, now=now - 200)
    store.set("heartbeat", now - 30)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 40, deployed_at=now - 40
    )
    _observe_probes_and_coverage(store, cfg, now - 30)
    assert tracker.reconcile(now=now - 30)[0]["status"] == "verified"

    # Roll back dep-fix at now - 20.
    store.set("heartbeat", now - 20)
    _observe_deployment(
        store,
        cfg,
        deployment_id="dep-old",
        commit_sha=SHA_OLD,
        now=now - 20,
        deployed_at=now - 300,
        rollback=True,
    )
    assert tracker.reconcile(now=now - 20)[0]["status"] == "rolled_back"

    # Reactivate the SAME dep-fix with its original pre-rollback deployed_at (now - 40).
    # Pre-rollback probes & logs from now - 30 are still within the 60s window, so without a
    # reactivation boundary they would falsely verify immediately!
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now, deployed_at=now - 40
    )
    (reactivated,) = tracker.reconcile(now=now)
    assert reactivated["status"] == "awaiting_verification"
    assert reactivated["probe_status"] == "pending"
    assert reactivated["coverage_status"] == "delayed"
    assert reactivated["verified_at"] is None

    # Once new probes and log coverage arrive AFTER reactivation, verification succeeds.
    store.set("heartbeat", now + 10)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now + 10, deployed_at=now - 40
    )
    _observe_probes_and_coverage(store, cfg, now + 10)
    (reverified,) = tracker.reconcile(now=now + 10)
    assert reverified["status"] == "verified"
    assert reverified["verified_at"] == now + 10
    store.close()


def test_healthy_http_successor_with_failed_or_stale_direct_check_stays_unverified(tmp_path):
    """Healthy HTTP successor stays unverified when the original direct check fails or is stale."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # Original incident on direct check 'http-latency'.
    _create_merged_repair(cfg, store, now=now - 200, kind="performance", key="http-latency")
    store.set("heartbeat", now - 40)
    _observe_deployment(
        store, cfg, deployment_id="dep-a", commit_sha=SHA_MERGED, now=now - 50, deployed_at=now - 50
    )
    _observe_probes_and_coverage(store, cfg, now - 40)
    store.observe(
        Observation("web", "http-latency", "performance", True, "Latency ok", {"latency_ms": 50}),
        cfg,
        now - 40,
    )
    assert tracker.reconcile(now=now - 40)[0]["status"] == "verified"

    # Deploy successor B at now - 10; HTTP probe passes, but original 'http-latency' check fails.
    store.set("heartbeat", now)
    _observe_deployment(store, cfg, deployment_id="dep-b", commit_sha=SHA_NEXT, now=now, deployed_at=now - 10)
    _observe_probes_and_coverage(store, cfg, now)
    store.observe(
        Observation("web", "http-latency", "performance", False, "Latency slow", {"latency_ms": 4000}),
        cfg,
        now,
    )
    (failed_direct,) = tracker.reconcile(now=now)
    assert failed_direct["status"] != "verified"
    assert failed_direct["status"] in {"probe_failed", "recurred"}

    # Also verify a non-HTTP direct check (e.g. 'custom-check') failing or stale on a healthy HTTP successor.
    store2 = Store(tmp_path / "custom")
    tracker2 = VerificationTracker(cfg, store2)
    _create_merged_repair(cfg, store2, now=now - 200, kind="availability", key="custom-check")
    store2.set("heartbeat", now - 40)
    _observe_deployment(
        store2, cfg, deployment_id="dep-a", commit_sha=SHA_MERGED, now=now - 50, deployed_at=now - 50
    )
    _observe_probes_and_coverage(store2, cfg, now - 40)
    store2.observe(Observation("web", "custom-check", "availability", True, "Custom ok", {}), cfg, now - 40)
    assert tracker2.reconcile(now=now - 40)[0]["status"] == "verified"

    # Successor B has fresh HTTP & coverage, but custom-check is stale (now - 40 < now - 10).
    store2.set("heartbeat", now)
    _observe_deployment(
        store2, cfg, deployment_id="dep-b", commit_sha=SHA_NEXT, now=now, deployed_at=now - 10
    )
    _observe_probes_and_coverage(store2, cfg, now)
    (stale_direct,) = tracker2.reconcile(now=now)
    assert stale_direct["status"] == "awaiting_verification"

    # Fail custom-check on successor B (without reopening incident yet via check row directly).
    with store2.db:
        store2.db.execute(
            "UPDATE checks SET healthy=0, checked=? WHERE target='web' AND key='custom-check'",
            (now,),
        )
    (failed_custom,) = tracker2.reconcile(now=now)
    assert failed_custom["status"] == "probe_failed"
    store.close()
    store2.close()


def test_formatting_reads_nested_timeline_recurrence_for_cli_incidents(tmp_path):
    """incident_message falls back to timeline.recurrence when top-level recurrence is absent."""
    cfg = _config(tmp_path)
    now = time.time()
    item = {
        "ref": "OW-0002",
        "target": "web",
        "key": "http",
        "kind": "availability",
        "severity": "critical",
        "title": "Health check failed",
        "status": "open",
        "updated": now,
        "occurrences": 1,
        "evidence": {"http_status": 503},
        "action": "No action taken",
        "next_step": "Inspect the incident.",
        "timeline": {
            "status": "recurred",
            "label": "Failure recurred",
            "steps": [{"title": "Recurrence", "label": "Recurred after recovery"}],
            "recurrence": {
                "incident_ref": "OW-0002",
                "prior_incident_ref": "OW-0001",
                "prior_repair_ref": "RF-0001",
                "after_verified_recovery": True,
                "auto_repair_paused": True,
                "last_known_working_revision": {"deployment_id": "dep-fix", "commit_sha": SHA_MERGED},
            },
        },
    }
    rendered = incident_message(item, cfg)
    assert "RECURRED" in rendered
    assert "RF-0001" in rendered
    assert "OW-0001" in rendered
    assert "dep-fix" in rendered
    assert "paused" in rendered.lower()


def test_delayed_event_between_deploy_and_verified_recovery_triggers_no_recurrence_or_pause(tmp_path):
    """A delayed log timestamped after deploy but before verified recovery causes no recurrence or pause."""
    cfg = _config(tmp_path, auto_fix=True)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _create_merged_repair(cfg, store, now=now - 300)
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 200, deployed_at=now - 200
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    (verified,) = tracker.reconcile(now=now - 100)
    assert verified["status"] == "verified"
    assert verified["verified_at"] == now - 100
    while pending := store.pending():
        for row in pending:
            store.delivered(row["id"], json.loads(row["payload"]))

    # Deliver a delayed failure at `now` whose actual event timestamp was now - 150 (after deploy
    # now - 200, but BEFORE verified recovery now - 100!).
    store.set("heartbeat", now)
    store.observe(
        Observation(
            "web",
            "http",
            "availability",
            False,
            "Delayed pre-recovery failure",
            {
                "http_status": 503,
                "deployment_id": "dep-fix",
                "timestamp": now - 150,
                "timestamp_estimated": False,
            },
            immediate=True,
        ),
        cfg,
        now,
    )
    delayed = store.incidents(status="open")[0]

    (after,) = tracker.reconcile(now=now)
    assert after["status"] != "recurred"
    assert after["recurrence"] is None
    assert tracker.auto_repair_paused(delayed) is None
    assert not any(json.loads(row["payload"]).get("event") == "recurred" for row in store.pending())
    store.close()


def test_working_revision_prefers_newer_healthy_b_over_older_verified_a(tmp_path):
    """If A was verified, B later worked, and C fails, recurrence recommends newer working B."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    # 1. Verify A at now - 200.
    _create_merged_repair(cfg, store, now=now - 300)
    store.set("heartbeat", now - 200)
    _observe_deployment(
        store, cfg, deployment_id="dep-a", commit_sha=SHA_MERGED, now=now - 220, deployed_at=now - 220
    )
    _observe_probes_and_coverage(store, cfg, now - 200)
    assert tracker.reconcile(now=now - 200)[0]["status"] == "verified"

    # 2. Deploy healthy successor B at now - 100 and record B as working.
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-b", commit_sha=SHA_NEXT, now=now - 110, deployed_at=now - 110
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    assert tracker.reconcile(now=now - 100)[0]["status"] == "verified"

    # 3. Deploy C and fail -> recurrence recommends B (observed now - 100), not older A (now - 200)!
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-c", commit_sha=SHA_UNRELATED, now=now - 10, deployed_at=now - 10
    )
    _observe_probes_and_coverage(store, cfg, now, http_healthy=False, http_status=503)
    (recurred,) = tracker.reconcile(now=now)
    assert recurred["status"] == "recurred"
    assert recurred["recurrence"]["failing_revision"]["deployment_id"] == "dep-c"
    assert recurred["recurrence"]["last_known_working_revision"]["deployment_id"] == "dep-b"
    store.close()


@pytest.mark.parametrize("concurrent", [False, True])
async def test_cleared_recurrence_pause_updates_reconciled_summary(tmp_path, monkeypatch, concurrent):
    """An owner acknowledgement survives even a simultaneous refresh of an older record."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()
    tracker = VerificationTracker(cfg, store)

    _, job = _create_merged_repair(cfg, store, now=now - 200)
    store.set("heartbeat", now - 100)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 120, deployed_at=now - 120
    )
    _observe_probes_and_coverage(store, cfg, now - 100)
    assert tracker.reconcile(now=now - 100)[0]["status"] == "verified"

    store.set("heartbeat", now - 20)
    _observe_deployment(
        store, cfg, deployment_id="dep-next", commit_sha=SHA_NEXT, now=now - 30, deployed_at=now - 30
    )
    _observe_probes_and_coverage(store, cfg, now - 20, http_healthy=False, http_status=503)
    paused = tracker.reconcile(now=now - 20)[0]
    assert paused["recurrence"]["auto_repair_paused"] is True
    assert "paused while you review" in paused["summary"].lower()

    store.set("heartbeat", now)
    # A record with an outdated summary needs a write even if the checks are unchanged.
    with store.db as db:
        db.execute("UPDATE repair_verifications SET payload=json_remove(payload,'$.summary')")
    with closing(Store(cfg.data_dir, timeout=0)) as owner_store:
        owner = VerificationTracker(cfg, owner_store)
        original = verification.recorded_repair_environment
        acknowledged = False

        def acknowledge_after_read(job, prior, target):
            nonlocal acknowledged
            if prior and not acknowledged:
                assert prior["recurrence"]["auto_repair_paused"]
                owner.clear_recurrence_pause(job["id"])
                acknowledged = True
            return original(job, prior, target)

        if concurrent:
            monkeypatch.setattr(verification, "recorded_repair_environment", acknowledge_after_read)
        else:
            owner.clear_recurrence_pause(job["id"])
        unpaused = (await retry_write(tracker.reconcile, now=now, max_attempts=3))[0]
        assert acknowledged is concurrent
    assert not store.db.in_transaction
    assert tracker.get(job["id"]) == unpaused
    assert unpaused["recurrence"]["alerted_at"] == paused["recurrence"]["alerted_at"]
    assert unpaused["status"] == "recurred"
    assert unpaused["recurrence"]["auto_repair_paused"] is False
    assert "paused while you review" not in unpaused["summary"].lower()
    assert "cleared after review" in unpaused["summary"].lower()
    store.close()


def test_legacy_repair_without_recorded_environment_stays_unknown_across_target_reconfig(tmp_path):
    """A legacy repair without recorded environment never inherits the live target environment."""
    from opswatch.verification import load_read_only_timelines

    cfg = _config(tmp_path)
    cfg.targets[0].environment = "production"
    store = Store(cfg.data_dir)
    Repairs(cfg, store)
    now = time.time()

    incident = store.observe(
        Observation("web", "http", "availability", False, "Down", {"http_status": 503}, "critical"),
        cfg,
        now - 120,
    )
    # Seed a legacy merged repair row with no recorded environment metadata.
    with store.db:
        store.db.execute(
            "INSERT INTO repair_jobs (incident,repository,status,created,updated,payload) "
            "VALUES (?,'web','merged',?,?,?)",
            (
                incident["ref"],
                now - 100,
                now - 100,
                json.dumps(
                    {
                        "evidence": incident,
                        "context": {
                            "target": {"id": "web", "name": "Store API", "kind": "railway"},
                            "checks": [],
                        },
                        "destination": ["owner/web", "main"],
                        "merge_commit_sha": SHA_MERGED,
                        "merged_at": now - 100,
                    }
                ),
            ),
        )
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-fix", commit_sha=SHA_MERGED, now=now - 20, deployed_at=now - 20
    )
    _observe_probes_and_coverage(store, cfg, now)

    tracker = VerificationTracker(cfg, store)
    (rec1,) = tracker.reconcile(now=now)
    assert rec1["status"] == "unknown"
    assert rec1["environment_id"] is None
    assert rec1["verified_at"] is None
    # Second reconcile keeps environment unknown rather than turning "unknown" into a concrete env ID.
    tracker.reconcile(now=now)
    rec2 = tracker.get("RF-0001")
    assert rec2["status"] == "unknown"
    assert rec2["environment_id"] is None

    # A new failure on the reconfigured production target must NOT link as a recurrence of the legacy merge.
    store.observe(
        Observation("web", "http", "availability", False, "Down again", {"http_status": 503}, "critical"),
        cfg,
        now + 10,
    )
    new_inc = store.incidents(status="open")[0]
    timelines, _ = load_read_only_timelines(store.db, cfg, [new_inc], now + 10, include_summaries=False)
    assert new_inc["ref"] not in timelines
    store.close()


def test_reviewed_sha_alone_without_merge_or_merged_head_stays_unknown(tmp_path):
    """Without merge_commit_sha or merged_head_sha, commit_sha alone cannot confirm deployment."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    now = time.time()

    _create_merged_repair(
        cfg,
        store,
        now=now - 120,
        merge_commit=None,
        reviewed_commit=SHA_REVIEWED,
        merged_head=None,
    )
    store.set("heartbeat", now)
    _observe_deployment(
        store, cfg, deployment_id="dep-rev", commit_sha=SHA_REVIEWED, now=now - 20, deployed_at=now - 20
    )
    _observe_probes_and_coverage(store, cfg, now)

    (record,) = VerificationTracker(cfg, store).reconcile(now=now)
    assert record["status"] == "unknown"
    assert record["deployment_status"] == "unknown"
    assert record["verified_at"] is None
    store.close()


def test_prune_respects_merge_order_active_work_and_owner_decisions(tmp_path):
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    old = int(time.time()) - 10 * 86400
    with store.db as db:
        for number, env, status, merged in (
            (1, "production", "verified", 6),
            (2, "production", "rolled_back", 8),
            (3, "production", "recurred", 8),
            (4, "production", "verified", 7),
            (5, "production", "awaiting_deployment", 3),
            (6, "staging", "verified", 1),
            (7, "production", "recurred", 1),
            (8, "production", "recurred", 2),
        ):
            repair, incident = f"RF-{number:04d}", f"OW-{number:04d}"
            payload = {"merged_at": old + merged}
            if status == "recurred":
                payload["recurrence"] = {"incident_ref": incident, "auto_repair_paused": number != 8}
                db.execute("INSERT INTO state VALUES (?,?)", (f"recurrence_alert:{repair}:{incident}", old))
            db.execute(
                "INSERT INTO repair_verifications VALUES (?,?, 'web',?,'http','availability',?,?,?)",
                (repair, incident, env, status, old + number, json.dumps(payload)),
            )
        db.executemany(
            "INSERT INTO known_working_revisions(target,environment,deployment_id,source,observed_at) "
            "VALUES('web',?,?,'healthy_checks',?)",
            [(env, f"dep-{i}", old + i) for i in range(30) for env in ("staging", "production")],
        )
    store.set("recurrence_alert:RF-0001:OW-4444", old)
    store.set("deploy-first-seen:web:production", {"first_seen": old})
    store.set("deploy-first-seen:web:staging", {"first_seen": old})
    store.set("deploy-first-seen:retired:production", {"first_seen": old})
    store.prune(1, targets=cfg.targets)
    assert {row[0] for row in db.execute("SELECT repair_id FROM repair_verifications")} == {
        "RF-0003",
        "RF-0005",
        "RF-0006",
        "RF-0007",
    }
    assert store.get("recurrence_alert:RF-0003:OW-0003") == old
    assert store.get("recurrence_alert:RF-0007:OW-0007") == old
    assert not store.get("recurrence_alert:RF-0008:OW-0008")
    assert not store.get("recurrence_alert:RF-0001:OW-4444")
    assert store.get("deploy-first-seen:web:production")
    assert not store.get("deploy-first-seen:web:staging")
    assert not store.get("deploy-first-seen:retired:production")
    assert db.execute("SELECT COUNT(*) FROM known_working_revisions").fetchone()[0] == 20
    for env in ("production", "staging"):
        assert [
            r["deployment_id"] for r in VerificationTracker(cfg, store).working_revisions("web", env)
        ] == [f"dep-{i}" for i in reversed(range(20, 30))]
    store.close()


def test_recovery_before_rollout_requires_manual_evidence_even_after_fresh_probes(tmp_path):
    cfg = _config(tmp_path)
    now = time.time()
    with closing(Store(cfg.data_dir)) as store:
        incident, job = _create_merged_repair(cfg, store, now=now - 120)
        _observe_probes_and_coverage(store, cfg, now - 90)
        assert store.incident(incident["ref"])["status"] == "resolved"
        for checked in (now, now + 60):
            store.set("heartbeat", checked)
            _observe_deployment(
                store, cfg, deployment_id="fix", commit_sha=SHA_MERGED, now=checked, deployed_at=now - 30
            )
            _observe_probes_and_coverage(store, cfg, checked)
            (record,) = VerificationTracker(cfg, store).reconcile(now=checked)
            assert record["status"] == "manual_verification_required"
            assert record["verified_at"] is None
            assert record["manual_verification_required"]
            assert "before deployment" in record["manual_verification_reason"]
            _, saved = verification.load_read_only_timelines(
                store.db, cfg, [], checked, repair_ids=[job["id"]]
            )
            assert saved[job["id"]]["status"] == record["status"]


@pytest.mark.parametrize("verified", [True, False])
def test_retired_incident_preserves_only_proven_recovery_with_fresh_evidence(tmp_path, verified):
    cfg = _config(tmp_path)
    now = time.time()
    then = now - 8 * 86400
    with closing(Store(cfg.data_dir)) as store:
        incident, job = _create_merged_repair(cfg, store, now=then - 120)
        store.set("heartbeat", then)
        _observe_deployment(
            store, cfg, deployment_id="fix", commit_sha=SHA_MERGED, now=then, deployed_at=then - 30
        )
        _observe_probes_and_coverage(store, cfg, then)
        if verified:
            assert VerificationTracker(cfg, store).reconcile(now=then)[0]["status"] == "verified"
        store.prune(1, targets=cfg.targets)
        assert not store.incident(incident["ref"])

    with closing(Store(cfg.data_dir)) as store:
        tracker = VerificationTracker(cfg, store)
        assert tracker.reconcile(now=now)[0]["status"] == "monitor_stopped"
        store.set("heartbeat", now)
        _observe_deployment(
            store, cfg, deployment_id="fix", commit_sha=SHA_MERGED, now=now, deployed_at=then - 30
        )
        _observe_probes_and_coverage(store, cfg, now)
        expected = "verified" if verified else "manual_verification_required"
        _, saved = verification.load_read_only_timelines(store.db, cfg, [], now, repair_ids=[job["id"]])
        assert saved[job["id"]]["status"] == expected
        (record,) = tracker.reconcile(now=now)
        assert record["status"] == expected
        assert record["verified_at"] == (then if verified else None)
        # A live provider signal or a new incident must still win over the old receipt.
        _observe_deployment(store, cfg, deployment_id="old", commit_sha=SHA_OLD, now=now + 1, rollback=True)
        assert tracker.reconcile(now=now + 1)[0]["status"] == "rolled_back"
        _observe_deployment(
            store, cfg, deployment_id="fix", commit_sha=SHA_MERGED, now=now + 2, deployed_at=then - 30
        )
        _observe_probes_and_coverage(store, cfg, now + 2)
        (restored,) = tracker.reconcile(now=now + 2)
        assert restored["status"] == "manual_verification_required"
        assert restored["verified_at"] is None


def test_expired_verifications_stay_retired_after_restart_and_reconciliation(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    tracker = VerificationTracker(cfg, store)
    now = time.time() - 7 * 86400
    for i in range(3):
        when = now + i * 1000
        _create_merged_repair(cfg, store, now=when - 120)
        store.set("heartbeat", when)
        _observe_deployment(
            store, cfg, deployment_id=f"dep-{i}", commit_sha=SHA_MERGED, now=when - 20, deployed_at=when - 20
        )
        _observe_probes_and_coverage(store, cfg, when)
        assert tracker.reconcile(now=when)[0]["status"] == "verified"
    assert len(tracker.list()) == 3
    store.prune(1, targets=cfg.targets)
    assert len(tracker.list()) == 1
    store.close()
    store = Store(cfg.data_dir)
    tracker = VerificationTracker(cfg, store)
    decoded = []
    original = verification._decode_repair_row

    def capture(row):
        decoded.append(row["id"])
        return original(row)

    monkeypatch.setattr(verification, "_decode_repair_row", capture)
    tracker.reconcile(target_id="web")
    store.set("heartbeat", time.time())
    tracker.reconcile()
    assert decoded == [3, 3]
    assert [row["repair_ref"] for row in tracker.list()] == ["RF-0003"]
    assert store.db.execute("SELECT count(*) FROM repair_jobs").fetchone()[0] == 3
    # A previously unseen merge can be older than the retention period. It
    # still needs a first assessment, even if it belongs to a different target.
    with store.db as db:
        db.execute(
            "INSERT INTO repair_jobs(incident,repository,status,created,updated,payload) "
            "SELECT 'OW-0004',repository,status,created,updated,"
            "json_set(payload,'$.evidence.target','other','$.evidence.id',4,'$.evidence.ref','OW-0004') "
            "FROM repair_jobs WHERE id=1"
        )
    assert tracker.reconcile(target_id="web")[0]["repair_ref"] == "RF-0003"
    assert db.execute("SELECT job_id FROM unverified_merges").fetchone()[0] == 4
    cfg.targets.append(cfg.targets[0].model_copy(update={"id": "other"}))
    (delayed,) = tracker.reconcile(target_id="other")
    assert delayed["repair_ref"] == "RF-0004"
    assert db.execute("SELECT job_id FROM unverified_merges").fetchone() is None
    store.close()


def test_upgrade_tracks_only_unassessed_merges_and_preserves_atomicity(tmp_path):
    cfg = _config(tmp_path)
    now = time.time()
    with closing(Store(cfg.data_dir)) as store:
        _create_merged_repair(cfg, store, now=now - 120)
        VerificationTracker(cfg, store).reconcile(now=now)
        # Reproduce the pre-upgrade tables with one assessed and one waiting merge.
        with store.db as db:
            for name in ("merge_created", "merge_changed", "merge_removed", "merge_assessed"):
                db.execute(f"DROP TRIGGER {name}")
            db.execute("DROP TABLE unverified_merges")
            db.execute(
                "INSERT INTO repair_jobs(incident,repository,status,created,updated,payload) "
                "SELECT 'OW-0002',repository,status,created,updated,payload FROM repair_jobs WHERE id=1"
            )
    with closing(Store(cfg.data_dir)) as store:
        db = store.db

        def waiting():
            return [r[0] for r in db.execute("SELECT job_id FROM unverified_merges")]

        assert waiting() == [2]
        db.execute("UPDATE repair_jobs SET status='closed' WHERE id=2")
        assert not waiting()
        db.rollback()
        assert waiting() == [2]
        db.execute("DELETE FROM repair_jobs WHERE id=2")
        assert not waiting()
        db.rollback()
        with db:
            db.execute("UPDATE repair_jobs SET payload='bad JSON' WHERE id=2")
            assert not waiting()
            db.execute(
                "UPDATE repair_jobs SET payload=(SELECT payload FROM repair_jobs WHERE id=1) WHERE id=2"
            )
        assert waiting() == [2]
        with db:
            db.execute(
                "INSERT INTO repair_verifications SELECT 'RF-0002',incident_ref,target,"
                "environment,condition_key,incident_kind,status,updated,payload "
                "FROM repair_verifications WHERE repair_id='RF-0001'"
            )
            assert not waiting()
            db.rollback()
        assert waiting() == [2]
        VerificationTracker(cfg, store).reconcile(now=now + 10)
        assert not waiting()


def test_large_merged_history_reconciles_in_bounded_batches_and_skips_unchanged_writes(tmp_path, monkeypatch):
    """Large history (>1000 merges) reconciles in bounded batches and skips unchanged writes."""
    cfg = _config(tmp_path)
    store = Store(cfg.data_dir)
    Repairs(cfg, store)
    now = int(time.time())

    # Seed 1050 historical merged jobs (> SQLite's default 999 parameter limit) across environments.
    rows_inc = []
    rows_job = []
    for i in range(1, 1051):
        env = "staging" if i % 2 == 0 else "production"
        rows_inc.append((f"log:bulk-{i % 5}", now - 2000 + i, now - 2000 + i))
        rows_job.append(
            (
                f"OW-{i:04d}",
                now - 1500 + i,
                now - 1500 + i,
                json.dumps(
                    {
                        "evidence": {
                            "id": i,
                            "ref": f"OW-{i:04d}",
                            "target": "web",
                            "key": f"log:bulk-{i % 5}",
                            "kind": "application error",
                        },
                        "context": {
                            "target": {"id": "web", "environment": env, "environment_id": env},
                            "checks": [],
                        },
                        "destination": ["owner/web", "main"],
                        "merge_commit_sha": SHA_MERGED,
                        "merged_at": now - 1500 + i,
                    }
                ),
            )
        )
    with store.db:
        store.db.executemany(
            "INSERT INTO incidents (target,key,kind,severity,title,evidence,status,opened,updated) "
            "VALUES ('web',?,'application error','warning','Old','{}','resolved',?,?)",
            rows_inc,
        )
        store.db.executemany(
            "INSERT INTO repair_jobs (incident,repository,status,created,updated,payload) "
            "VALUES (?,'web','merged',?,?,?)",
            rows_job,
        )

    tracker = VerificationTracker(cfg, store)
    # Simulate a corrected GitHub merge timestamp committed by another worker
    # just after the first batch. The remaining work must use the new ordering.
    starts = []
    with closing(Store(cfg.data_dir, timeout=0)) as worker:

        def between_batches(statement):
            if statement == "BEGIN":
                starts.append(statement)
                if len(starts) == 2:
                    with worker.db as db:
                        db.execute(
                            "UPDATE repair_jobs SET payload=json_set(payload,'$.merged_at',?) WHERE id=501",
                            (now - 10,),
                        )

        store.db.set_trace_callback(between_batches)
        try:
            first = tracker.reconcile(now=now)
        finally:
            store.db.set_trace_callback(None)
    assert len(first) == 1050
    assert len(starts) > 1
    assert tracker.get("RF-0501")["merged_at"] == now - 10

    # Only the latest payload per condition (5 keys * 2 envs) needs to be decoded again.
    original = verification._decode_repair_row
    decoded = []

    def count(row):
        decoded.append(row["id"])
        return original(row)

    monkeypatch.setattr(verification, "_decode_repair_row", count)
    before_changes = store.db.total_changes
    second = tracker.reconcile(now=now + 5)
    assert len(second) == len(decoded) == 10
    assert 501 in decoded
    assert 1041 not in decoded
    assert store.db.total_changes == before_changes

    # Both local and external writes invalidate the cached IDs. An unchanged
    # refresh still reads evidence but never ranks the history again.
    queries = []
    store.db.set_trace_callback(queries.append)
    try:
        tracker.reconcile(now=now + 6)
        assert not any("WITH scope AS" in sql for sql in queries)
        for local, number, merged_at in ((False, 511, now - 5), (True, 521, now - 4)):
            with closing(Store(cfg.data_dir)) as other:
                with store.db if local else other.db as db:
                    db.execute(
                        "UPDATE repair_jobs SET payload=json_set(payload,'$.merged_at',?) WHERE id=?",
                        (merged_at, number),
                    )
            decoded.clear()
            tracker.reconcile(now=now + 7)
            assert len(decoded) == 10
            assert number in decoded
            assert 501 not in decoded
    finally:
        store.db.set_trace_callback(None)

    # _recurrence_paused stays bounded and selects the latest matching environment merge.
    probe_inc = store.observe(
        Observation(
            "web",
            "log:bulk-1",
            "application error",
            False,
            "New failure",
            {"message": "TypeError: boom", "timestamp": now + 10},
            immediate=True,
        ),
        cfg,
        now + 10,
    )
    assert Repairs(cfg, store)._recurrence_paused(probe_inc) is True
    store.close()
