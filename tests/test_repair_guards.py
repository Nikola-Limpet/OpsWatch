import json
import time
from pathlib import Path

import pytest

from opswatch.config import Config
from opswatch.repairs import Repairs, RepairWorker
from opswatch.selection import set_selection
from opswatch.storage import Store
from opswatch.types import Observation


@pytest.fixture
def worker(tmp_path):
    config = Config.model_validate(
        {
            "data_dir": str(tmp_path / "data"),
            "repair": {
                "enabled": True,
                "auto_fix": True,
                "repositories": [
                    {
                        "id": "web",
                        "github": "owner/web",
                        "setup": [["setup"]],
                        "checks": [["lint"], ["test"]],
                    },
                    {"id": "api", "github": "owner/api", "checks": [["test"]]},
                ],
            },
            "targets": [
                {
                    "id": "web",
                    "name": "Web",
                    "kind": "http",
                    "url": "https://example.com",
                    "repair_repo": "web",
                }
            ],
        }
    )
    store = Store(config.data_dir)
    observation = Observation(
        "web",
        "error",
        "application error",
        False,
        "Unhandled exception",
        {"message": "TypeError: missing customer.id at src/order.ts:12"},
        immediate=True,
    )
    store.observe(observation, config, time.time() - 180)
    store.observe(observation, config)
    yield RepairWorker(config, store)
    store.close()


async def run_job(worker, monkeypatch, job, during=None, change=None, observe=None):
    calls = []

    async def command(argv, **kwargs):
        calls.append(argv)
        if observe:
            observe(argv, kwargs)
        if during in argv:
            change()
        if argv[:3] == ["gh", "repo", "view"]:
            return json.dumps({"nameWithOwner": argv[3], "viewerPermission": "WRITE"})
        if argv[0] == "codex":
            report = Path(argv[argv.index("--output-last-message") + 1])
            report.write_text(json.dumps({"outcome": "fixed", "summary": "Check missing customer"}))
        if "write-tree" in argv:
            return "b" * 40
        if "commit-tree" in argv:
            return "c" * 40
        if "rev-parse" in argv:
            return "a" * 40
        if "symbolic-ref" in argv:
            return job["branch"]
        if "diff" in argv and "--name-only" in argv and "--cached" in argv:
            return "app.py\0"
        if argv[:3] == ["gh", "pr", "create"]:
            return f"https://github.com/{argv[argv.index('--repo') + 1]}/pull/1"
        return ""

    monkeypatch.setattr("opswatch.repairs.run", command)
    await worker.execute(job)
    return worker.jobs.get(job["id"]), calls


def resolve(worker):
    recovery = Observation("web", "error", "application error", True, "Recovered")
    for _ in range(worker.config.recoveries_before_alert):
        worker.store.observe(recovery, worker.config)


@pytest.mark.parametrize("during", ["clone", "setup", "codex", "lint", "test", "update-ref"])
async def test_recovery_stops_automatic_repair_at_phase_boundary(worker, monkeypatch, during):
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()
    result, calls = await run_job(worker, monkeypatch, job, during, lambda: resolve(worker))
    assert result["status"] == "cancelled"
    assert "recovered" in result["summary"]
    assert during in calls[-1]
    assert not any("push" in args or "create" in args for args in calls)


async def test_automatic_evidence_can_age_out_during_coding(worker, monkeypatch):
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()

    def age_evidence():
        with worker.store.db:
            worker.store.db.execute("UPDATE incidents SET updated=updated-1000")

    result, calls = await run_job(worker, monkeypatch, job, "codex", age_evidence)
    assert result["status"] == "cancelled" and "stale" in result["summary"]
    assert "codex" in calls[-1]


@pytest.mark.parametrize(("field", "value"), [("github", "owner/other"), ("base", "release")])
def test_restart_cannot_redirect_a_queued_repair_to_a_new_destination(worker, field, value):
    job = worker.jobs.enqueue_automatic()[0]
    changed = worker.config.model_copy(deep=True)
    setattr(changed.repair.repositories[0], field, value)
    restarted = RepairWorker(changed, worker.store)
    assert restarted.jobs.claim() is None
    result = worker.jobs.get(job["id"])
    assert result["status"] == "cancelled" and "repository" in result["summary"]


@pytest.mark.parametrize("change", ["mapping", "destination", "missing"])
def test_new_automatic_job_does_not_use_a_superseded_mapping(worker, tmp_path, change):
    path = worker.config._source_path = tmp_path / "settings.yaml"
    changed = worker.config.model_copy(deep=True)
    if change == "mapping":
        changed.targets[0].repair_repo = "api"
    elif change == "destination":
        changed.repair.repositories[0].github = "owner/other"
    if change != "missing":
        path.write_text(changed.model_dump_json())
    assert worker.jobs.enqueue_automatic() == []
    assert worker.jobs.list() == []


@pytest.mark.parametrize(
    "change", ["disabled", "remapped", "unmapped", "policy-off", "destination", "invalid"]
)
async def test_saved_changes_during_validation_prevent_publication(worker, monkeypatch, tmp_path, change):
    config = worker.config
    path = config._source_path = tmp_path / "settings.yaml"
    path.write_text(config.model_dump_json())
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()

    def edit():
        other = config.model_copy(deep=True)
        if change == "disabled":
            set_selection(other, "services", "web", False)
            return
        if change == "invalid":
            path.write_text("targets: [")
            return
        if change == "policy-off":
            other.repair.auto_fix = False
        elif change == "destination":
            other.repair.repositories[0].github = "owner/other"
        else:
            other.targets[0].repair_repo = "api" if change == "remapped" else None
        path.write_text(other.model_dump_json())

    result, calls = await run_job(worker, monkeypatch, job, "test", edit)
    assert result["status"] == "cancelled"
    assert result["summary"] and result["worktree"]
    assert not any("push" in args or "create" in args for args in calls)


@pytest.mark.parametrize("during", ["codex", "lint", "update-ref"])
async def test_operator_can_cancel_manual_repair_from_another_connection(worker, monkeypatch, during):
    worker.jobs.enqueue(worker.store.incidents()[0]["ref"], "owner")
    job = worker.jobs.claim()
    other = Store(worker.config.data_dir)
    try:
        operator = Repairs(worker.config, other)
        result, calls = await run_job(worker, monkeypatch, job, during, lambda: operator.cancel(job["id"]))
    finally:
        other.close()
    assert result["status"] == "cancelled"
    assert during in calls[-1]
    assert not any("push" in args or "create" in args for args in calls)


async def test_stale_queued_copy_cannot_restart_cancelled_job(worker, monkeypatch):
    job = worker.jobs.enqueue(worker.store.incidents()[0]["ref"], "owner")
    worker.jobs.cancel(job["id"])
    result, calls = await run_job(worker, monkeypatch, job)
    assert result["status"] == "cancelled"
    assert calls == []


async def test_cancellation_wins_over_a_simultaneous_check_failure(worker, monkeypatch):
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()

    def fail_after_cancel():
        worker.jobs.cancel(job["id"])
        raise RuntimeError("Validation failed")

    result, calls = await run_job(worker, monkeypatch, job, "lint", fail_after_cancel)
    assert result["status"] == "cancelled"
    assert "lint" in calls[-1] and "error" not in result


async def test_publication_refuses_late_cancellation_and_records_the_draft(worker, monkeypatch):
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()

    def cancel_after_publication_started():
        with pytest.raises(ValueError, match="Publishing has started"):
            worker.jobs.cancel(job["id"])

    result, calls = await run_job(worker, monkeypatch, job, "push", cancel_after_publication_started)
    assert result["status"] == "pr_open"
    assert result["pr_url"] == "https://github.com/owner/web/pull/1"
    assert "--draft" in calls[-1]


@pytest.mark.parametrize("change", ["disabled", "remapped", "repairs-off"])
async def test_mapped_manual_job_still_requires_enabled_service_and_repository(worker, monkeypatch, change):
    worker.jobs.enqueue(worker.store.incidents()[0]["ref"], "owner")
    job = worker.jobs.claim()

    def edit():
        if change == "disabled":
            worker.config.targets[0].enabled = False
        elif change == "remapped":
            worker.config.targets[0].repair_repo = "api"
        else:
            worker.config.repair.enabled = False

    result, calls = await run_job(worker, monkeypatch, job, "update-ref", edit)
    assert result["status"] == "cancelled"
    assert "update-ref" in calls[-1]


async def test_explicit_manual_repository_allows_recovered_incident_with_auto_fix_off(worker, monkeypatch):
    worker.config.repair.auto_fix = False
    worker.jobs.enqueue(worker.store.incidents()[0]["ref"], "owner", "api")
    job = worker.jobs.claim()
    result, calls = await run_job(worker, monkeypatch, job, "codex", lambda: resolve(worker))
    assert result["status"] == "pr_open"
    assert result["pr_url"] == "https://github.com/owner/api/pull/1"
    assert "--draft" in calls[-1]


async def test_recovery_during_push_records_pushed_branch_without_opening_pr(worker, monkeypatch):
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()
    result, calls = await run_job(worker, monkeypatch, job, "push", lambda: resolve(worker))
    assert result["status"] == "interrupted"
    assert "push" in result["summary"] and job["branch"] in result["summary"]
    assert "push" in calls[-1] and "pr_url" not in result


def test_legacy_queue_entries_with_no_verified_destination_stop_for_review(worker):
    queued = worker.jobs.enqueue_automatic()[0]
    with worker.store.db:
        worker.store.db.execute("UPDATE repair_jobs SET payload=json_remove(payload,'$.destination')")
    assert worker.jobs.claim() is None
    job = worker.jobs.get(queued["id"])
    assert job["status"] == "cancelled" and "destination" in job["summary"]


def test_future_incident_timestamp_cannot_start_automatic_work(worker):
    with worker.store.db:
        worker.store.db.execute("UPDATE incidents SET updated=updated+3600")
    assert worker.jobs.enqueue_automatic() == []


async def test_github_credentials_stay_with_controller_and_push_uses_verified_commit(worker, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "synthetic-github-token")
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-github-token")
    monkeypatch.setenv("SSH_AUTH_SOCK", "synthetic-socket")
    monkeypatch.setenv("CODEX_HOME", "/example/saved-codex-login")
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()
    credentials = {"GH_TOKEN", "GITHUB_TOKEN"}
    root = Path(worker.config.data_dir) / "repairs" / job["id"]

    def observe(argv, kwargs):
        env = kwargs["env"]
        assert "SSH_AUTH_SOCK" not in env
        if argv[0] == "gh" or "clone" in argv or "push" in argv:
            assert credentials <= env.keys()
        else:
            assert credentials.isdisjoint(env)
        if argv[0] in {"setup", "lint", "test", "codex"}:
            assert env["HOME"] == str(root / "task-home")
            assert ("CODEX_HOME" in env) == (argv[0] == "codex")
        if argv[0] == "codex":
            assert "sandbox_workspace_write.network_access=false" in argv
            assert "--add-dir" not in argv
        if "push" in argv:
            assert argv[-1] == "c" * 40 + ":refs/heads/" + job["branch"]
        if argv[:3] == ["gh", "pr", "create"]:
            assert "--draft" in argv and "Unhandled exception" not in " ".join(argv)
            body = (root / "pr-body.md").read_text()
            assert "Check missing customer" not in body
            assert "Unhandled exception" not in body and "lint" not in body

    result, _ = await run_job(worker, monkeypatch, job, observe=observe)
    assert result["status"] == "pr_open"
    assert result["commit_sha"] == "c" * 40
    assert result["summary"] == "Check missing customer"
