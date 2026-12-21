import asyncio
import json
import sqlite3
import time
from pathlib import Path

import pytest

from opswatch.cli import execute, parser
from opswatch.config import Config
from opswatch.repairs import Repairs, RepairWorker, reviewable_outcome
from opswatch.selection import set_selection
from opswatch.storage import Store
from opswatch.types import Observation


@pytest.fixture
def worker(tmp_path, codex_login):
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


PASS = {"verdict": "pass", "summary": "No issues", "findings": []}
CHANGE = {
    "verdict": "changes_requested",
    "summary": "Missing error path",
    "findings": [
        {
            "severity": "High",
            "category": "Reliability",
            "path": "app.py",
            "line": 8,
            "side": "new",
            "problem": "Missing customer throws. token=private-value",
            "fix": "Handle an absent customer.",
            "verify": "Check the missing customer case.",
        }
    ],
}


async def run_job(
    worker,
    monkeypatch,
    job,
    during=None,
    change=None,
    observe=None,
    view_pr=None,
    *,
    review_results=None,
    revised=False,
):
    calls = []
    tree = "b" * 40

    async def command(argv, **kwargs):
        nonlocal tree
        calls.append(argv)
        if observe:
            observe(argv, kwargs)
        if during in argv:
            change()
        if view_pr and argv[:3] == ["gh", "pr", "view"]:
            return await view_pr(argv, **kwargs)
        if argv[:3] == ["gh", "repo", "view"]:
            return json.dumps({"nameWithOwner": argv[3], "viewerPermission": "WRITE"})
        if argv[0] == "codex":
            report = Path(argv[argv.index("--output-last-message") + 1])
            if "read-only" in argv:
                review = next(review_results) if review_results else PASS
                if isinstance(review, Exception):
                    raise review
                schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
                if "security" in schema["required"]:
                    checks = dict(access="unaffected", privacy="unaffected", delivery="unaffected")
                    review = {"security": checks, **review}
                report.write_text(json.dumps(review))
            else:
                if revised and report.name == "correction.json":
                    tree = "d" * 40
                report.write_text(json.dumps({"outcome": "fixed", "summary": "Check missing customer"}))
        if "--unified=8" in argv:
            assert tree in argv
            return f"diff --git a/app.py b/app.py\n@@ -8 +8 @@\n-foo\n+{tree}\n"
        if "write-tree" in argv:
            return tree
        if "commit-tree" in argv:
            return "c" * 40
        if "rev-parse" in argv:
            return "a" * 40
        if "symbolic-ref" in argv:
            return job["branch"]
        if "diff" in argv and "--name-only" in argv and "--cached" in argv:
            return "app.py\0"
        if argv[:3] == ["gh", "pr", "create"]:
            number = int(job["id"][3:]) if view_pr else 1
            return f"https://github.com/{argv[argv.index('--repo') + 1]}/pull/{number}"
        return ""

    monkeypatch.setattr("opswatch.repairs.run", command)
    monkeypatch.setattr("opswatch.repairs._worktree_link", lambda _: "gitdir: synthetic")
    await worker.execute(job)
    return worker.jobs.get(job["id"]), calls


def resolve(worker):
    recovery = Observation("web", "error", "application error", True, "Recovered")
    for _ in range(worker.config.recoveries_before_alert):
        worker.store.observe(recovery, worker.config)


@pytest.mark.parametrize(
    ("prior", "current", "healthy", "allowed"),
    [
        (None, None, True, False),
        ("one", "one", True, False),
        ("one", "two", True, True),
        ("one", "two", None, False),
        ("one", "two", False, False),
    ],
)
def test_new_incident_cannot_repeat_a_repair_without_a_changed_deployment(
    worker, prior, current, healthy, allowed
):
    worker.config.repair.auto_fix_cooldown_seconds = 0

    def deploy(value, serving):
        worker.store.observe(
            Observation("web", "deployment", "deployment", serving, "Deploy", {"deployment_id": value}),
            worker.config,
        )

    deploy(prior, True)
    first = worker.jobs.enqueue_automatic()[0]
    worker.jobs.update(first["id"], "blocked")
    resolve(worker)
    event = Observation(
        "web",
        "error",
        "application error",
        False,
        "Failure",
        {"message": "TypeError: unexpected value in app.py:95"},
        immediate=True,
    )
    worker.store.observe(event, worker.config, time.time() - 180)
    worker.store.observe(event, worker.config)
    deploy(current, healthy)
    item = next(i for i in worker.store.incidents() if i["key"] == "error")
    assert item["ref"] != first["incident"]
    assert bool(worker.jobs.enqueue_automatic()) is allowed
    if not allowed:
        assert worker.jobs.enqueue(item["ref"], "owner")["requested_by"] == "owner"


def test_quiet_only_legacy_record_cannot_queue_a_repair(worker):
    from opswatch.dashboard import repair_capability

    with worker.store.db as db:
        db.execute("UPDATE incidents SET evidence=?", (json.dumps({"quiet_seconds": 600}),))
    item = worker.store.incident("OW-0001")
    capability = repair_capability(item, worker.config)
    assert not capability["available"]
    assert "evidence" in capability["reason"]
    with pytest.raises(ValueError, match="evidence"):
        worker.jobs.enqueue("OW-0001", "owner")


def test_repair_pins_only_relevant_checks_and_excludes_target_secrets(worker):
    target = worker.config.targets[0]
    target.headers_env = "HEADER_CREDENTIAL_NAME"
    target.url = "https://example.com/check?private=hidden"
    worker.store.observe(
        Observation(
            "web",
            "http",
            "availability",
            True,
            "Reachable",
            {
                "http_status": 200,
                "url": target.url,
                "headers": {"secret": "hidden"},
            },
        ),
        worker.config,
    )
    context = worker.jobs.enqueue_automatic()[0]["context"]
    assert context["target"]["url"] == "https://example.com"
    assert context["checks"][0]["evidence"] == {"http_status": 200}
    assert "hidden" not in str(context) and "HEADER_CREDENTIAL_NAME" not in str(context)


async def test_publishing_supersedes_only_blocked_attempts_for_this_incident(worker, monkeypatch):
    old = worker.jobs.enqueue("OW-0001", "owner")
    worker.jobs.update(old["id"], "blocked", error="Test failed")
    other = worker.jobs.enqueue("OW-0001", "owner", "api")
    worker.jobs.update(other["id"], "blocked")
    current = worker.jobs.enqueue("OW-0001", "owner")
    result, _ = await run_job(worker, monkeypatch, worker.jobs.claim())
    previous = worker.jobs.get(old["id"])
    assert result["status"] == "pr_open"
    assert previous["status"] == "superseded" and previous["superseded_by"] == current["id"]
    assert previous["error"] == "Test failed" and previous["pr_url"] == result["pr_url"]
    assert worker.jobs.get(other["id"])["status"] == "blocked"


@pytest.mark.parametrize("during", ["clone", "setup", "codex", "lint", "test", "read-only", "update-ref"])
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
    assert result["status"] == "cancelled"
    assert "stale" in result["summary"]
    assert "codex" in calls[-1]


@pytest.mark.parametrize(("field", "value"), [("github", "owner/other"), ("base", "release")])
def test_restart_cannot_redirect_a_queued_repair_to_a_new_destination(worker, field, value):
    job = worker.jobs.enqueue_automatic()[0]
    changed = worker.config.model_copy(deep=True)
    setattr(changed.repair.repositories[0], field, value)
    restarted = RepairWorker(changed, worker.store)
    assert restarted.jobs.claim() is None
    result = worker.jobs.get(job["id"])
    assert result["status"] == "cancelled"
    assert "repository" in result["summary"]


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
    assert result["summary"]
    assert result["worktree"]
    assert not any("push" in args or "create" in args for args in calls)


@pytest.mark.parametrize("during", ["codex", "lint", "read-only", "update-ref"])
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
    assert "lint" in calls[-1]
    assert "error" not in result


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
    assert "push" in result["summary"]
    assert job["branch"] in result["summary"]
    assert "push" in calls[-1]
    assert "pr_url" not in result


def test_legacy_queue_entries_with_no_verified_destination_stop_for_review(worker):
    queued = worker.jobs.enqueue_automatic()[0]
    with worker.store.db:
        worker.store.db.execute("UPDATE repair_jobs SET payload=json_remove(payload,'$.destination')")
    assert worker.jobs.claim() is None
    job = worker.jobs.get(queued["id"])
    assert job["status"] == "cancelled"
    assert "destination" in job["summary"]


def test_future_incident_timestamp_cannot_start_automatic_work(worker):
    with worker.store.db:
        worker.store.db.execute("UPDATE incidents SET updated=updated+3600")
    assert worker.jobs.enqueue_automatic() == []


async def test_bad_login_stops_before_checkout_or_coding(worker, monkeypatch, codex_login):
    worker.jobs.enqueue_automatic()
    codex_login.side_effect = RuntimeError("private-provider-response")
    result, calls = await run_job(worker, monkeypatch, worker.jobs.claim())
    assert result["status"] == "blocked" and "codex login" in result["error"]
    assert "private-provider-response" not in str(result)
    assert not calls


async def test_incompatible_hermes_provider_does_not_start_codex(worker, monkeypatch, codex_login):
    worker.config.agent.provider = "anthropic"
    worker.jobs.enqueue_automatic()
    result, calls = await run_job(worker, monkeypatch, worker.jobs.claim())
    assert result["status"] == "blocked" and "repair.model" in result["error"]
    assert not calls
    codex_login.assert_not_called()


async def test_github_credentials_stay_with_controller_and_push_uses_verified_commit(
    worker, monkeypatch, codex_login
):
    monkeypatch.setenv("GH_TOKEN", "synthetic-github-token")
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-github-token")
    monkeypatch.setenv("SSH_AUTH_SOCK", "synthetic-socket")
    monkeypatch.setenv("CODEX_HOME", "/example/saved-codex-login")
    monkeypatch.setenv("CODEX_API_KEY", "only-for-codex")
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()
    credentials = {"GH_TOKEN", "GITHUB_TOKEN"}
    root = Path(worker.config.data_dir) / "repairs" / job["id"]

    def observe(argv, kwargs):
        env = kwargs["env"]
        assert "SSH_AUTH_SOCK" not in env
        assert ("CODEX_API_KEY" in env) == (argv[0] == "codex")
        assert "only-for-codex" not in str(argv)
        if argv[0] == "gh" or "clone" in argv or "push" in argv:
            assert credentials <= env.keys()
        else:
            assert credentials.isdisjoint(env)
        if "read-only" in argv:
            assert env["HOME"] == kwargs["cwd"]
            assert "CODEX_HOME" in env
            assert "--add-dir" not in argv
            return
        if argv[0] in {"setup", "lint", "test", "codex"}:
            assert env["HOME"] == str(root / "task-home")
            assert ("CODEX_HOME" in env) == (argv[0] == "codex")
        if argv[0] == "codex":
            assert "sandbox_workspace_write.network_access=false" in argv
            assert 'shell_environment_policy.inherit="core"' in argv
            assert any('CODEX_API_KEY="exclude"' in arg for arg in argv)
            assert "--add-dir" not in argv
        if "push" in argv:
            assert argv[-1] == "c" * 40 + ":refs/heads/" + job["branch"]
        if argv[:3] == ["gh", "pr", "create"]:
            assert "--draft" in argv
            assert "Unhandled exception" not in " ".join(argv)
            body = (root / "pr-body.md").read_text()
            assert "Check missing customer" not in body
            assert "Unhandled exception" not in body
            assert "lint" not in body

    result, _ = await run_job(worker, monkeypatch, job, observe=observe)
    assert result["status"] == "pr_open"
    assert result["commit_sha"] == "c" * 40
    assert result["summary"] == "Check missing customer"
    assert codex_login.await_args.args[0] == ["codex", "--version"]
    assert "CODEX_API_KEY" not in codex_login.await_args.kwargs["env"]


async def test_setup_refreshes_both_the_prompt_and_the_durable_repair_evidence(worker, monkeypatch):
    worker.jobs.enqueue_automatic()
    job = worker.jobs.claim()
    latest = "TypeError: invalid customer record at src/order.ts:95"
    prompts = []

    def update():
        worker.store.observe(
            Observation(
                "web",
                "error",
                "application error",
                False,
                "Still failing",
                {"message": latest},
                immediate=True,
            ),
            worker.config,
        )

    def observe(argv, kwargs):
        if argv[0] == "codex":
            prompts.append(kwargs["stdin"])

    result, _ = await run_job(worker, monkeypatch, job, "setup", update, observe)
    assert result["status"] == "pr_open"
    assert latest in prompts[0]
    assert result["evidence"]["evidence"]["message"] == latest
    assert result["evidence"]["occurrences"] == 3


@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("change", ["key", "opened"])
def test_a_reused_legacy_reference_cannot_attach_an_old_job_to_another_failure(worker, automatic, change):
    worker.config.repair.auto_fix_cooldown_seconds = 0
    jobs = worker.jobs
    ref = worker.store.incidents()[0]["ref"]
    queued = jobs.enqueue_automatic()[0] if automatic else jobs.enqueue(ref, "owner")
    # Simulate pre-upgrade databases with an old job and a recycled incident number.
    with worker.store.db as db:
        if change == "key":
            db.execute("UPDATE incidents SET key='different-error'")
        else:
            db.execute("UPDATE incidents SET opened=opened-120")
    new = jobs.enqueue_automatic()[0] if automatic else jobs.enqueue(ref, "owner")
    assert new["id"] != queued["id"]
    assert jobs.claim()["id"] == new["id"]
    assert jobs.get(queued["id"])["status"] == "cancelled"
    assert "reused" in jobs.get(queued["id"])["summary"]


@pytest.mark.parametrize("setting", ["max_per_day", "auto_fix_cooldown_seconds"])
def test_worker_honors_stricter_saved_limits_without_restart(worker, tmp_path, setting):
    worker.config.repair.auto_fix_cooldown_seconds = 0
    job = worker.jobs.enqueue_automatic()[0]
    worker.jobs.update(job["id"], "blocked")
    now = time.time()
    condition = Observation(
        "web",
        "another",
        "application error",
        False,
        "Another failure",
        {"message": "TypeError: invalid record at src/order.ts:15"},
        immediate=True,
    )
    worker.store.observe(condition, worker.config, now - 180)
    worker.store.observe(condition, worker.config, now)
    path = worker.config._source_path = tmp_path / "settings.yaml"
    saved = worker.config.model_copy(deep=True)
    setattr(saved.repair, setting, 1 if setting == "max_per_day" else 3600)
    path.write_text(saved.model_dump_json())
    assert worker.jobs.enqueue_automatic() == []
    if setting == "max_per_day":
        incident_ref = worker.store.incidents()[0]["ref"]
        with pytest.raises(ValueError, match="Daily repair-job limit"):
            worker.jobs.enqueue(incident_ref, "owner")
    assert len(worker.jobs.list()) == 1


def test_job_record_preserves_all_checked_paths_and_redacts_each_entry(worker):
    job = worker.jobs.enqueue_automatic()[0]
    paths = [f"src/file{i}.py" for i in range(50)]
    checks = [f"check-{i}" for i in range(22)] + ["verify token=private-value"]
    worker.jobs.update(job["id"], "publishing", changed_files=paths, checks=checks)
    recorded = worker.jobs.get(job["id"])
    assert recorded["changed_files"] == paths
    assert len(recorded["checks"]) == len(checks)
    assert "private-value" not in recorded["checks"][-1]


def test_unrelated_incidents_cannot_hide_eligible_work_beyond_dashboard_limit(worker):
    with worker.store.db as db:
        db.executemany(
            "INSERT INTO incidents(target,key,kind,evidence,status,updated) "
            "VALUES('other',?,'security','{}','open',?)",
            [(f"scan:{n}", time.time()) for n in range(201)],
        )
    assert worker.jobs.enqueue_automatic()[0]["incident"] == "OW-0001"


@pytest.mark.parametrize("running", [False, True])
async def test_local_cancel_command_works_without_telegram(worker, running, capsys):
    job = worker.jobs.enqueue_automatic()[0]
    if running:
        worker.jobs.claim()
    args = parser().parse_args(["cancel-repair", job["id"].lower()])
    await execute(args, worker.config, worker.store)
    expected = "cancel_requested" if running else "cancelled"
    assert worker.jobs.get(job["id"])["status"] == expected
    assert expected.replace("_", " ").upper() in capsys.readouterr().out
    assert worker.jobs.claim() is None


async def test_local_cancel_cannot_undo_publication_or_target_an_incident(worker):
    job = worker.jobs.enqueue_automatic()[0]
    worker.jobs.update(job["id"], "publishing")
    for ref, message in ((job["id"], "Publishing has started"), (job["incident"], "not found")):
        args = parser().parse_args(["cancel-repair", ref])
        with pytest.raises(ValueError, match=message):
            await execute(args, worker.config, worker.store)
    assert worker.jobs.get(job["id"])["status"] == "publishing"


async def test_reviewed_retry_is_explicit_atomic_and_preserves_policy(worker):
    jobs = worker.jobs
    original = jobs.enqueue_automatic()[0]
    ref = original["id"]
    jobs.claim()
    jobs.update(ref, "coding", worktree="/retained")
    jobs.recover_interrupted()
    assert jobs.enqueue_automatic() == []
    assert jobs.enqueue(original["incident"], "owner")["id"] == ref
    with pytest.raises(SystemExit):
        parser().parse_args(["retry-repair", ref])
    args = parser().parse_args(["retry-repair", ref.lower(), "--reviewed"])
    await execute(args, worker.config, worker.store)
    retry, interrupted = jobs.list()
    assert interrupted["worktree"] == "/retained"
    assert interrupted["status"] == "interrupted"
    assert interrupted["interrupted_phase"] == "coding"
    assert retry["retry_of"] == ref
    assert retry["reviewed_by"] == "local-cli"
    assert retry["branch"] != original["branch"]
    assert retry["status"] == "queued"
    with pytest.raises(ValueError, match=retry["id"]):
        await worker.retry_reviewed(ref)
    worker.config.repair.auto_fix = False
    assert jobs.claim() is None
    assert jobs.get(retry["id"])["status"] == "cancelled"


@pytest.mark.parametrize("status", ["publishing", "pr_open", "merged", "interrupted"])
async def test_reviewed_retry_refuses_publication_and_legacy_ambiguity(worker, status):
    jobs = worker.jobs
    ref = jobs.enqueue_automatic()[0]["id"]
    jobs.update(ref, status)
    jobs.recover_interrupted()
    with pytest.raises(ValueError, match="GitHub"):
        await worker.retry_reviewed(ref)
    assert len(jobs.list()) == 1


async def test_reviewed_retry_respects_budget_mapping_and_incident_recovery(worker):
    jobs = worker.jobs
    ref = jobs.enqueue("OW-0001", "owner")["id"]
    jobs.claim()
    jobs.recover_interrupted()
    worker.config.repair.max_per_day = 1
    with pytest.raises(ValueError, match="Daily"):
        await worker.retry_reviewed(ref)
    worker.config.repair.max_per_day = 4
    worker.config.targets[0].repair_repo = "api"
    with pytest.raises(ValueError, match="mapping"):
        await worker.retry_reviewed(ref)
    worker.config.targets[0].repair_repo = "web"
    retry = await worker.retry_reviewed(ref)
    with worker.store.db as db:
        db.execute("UPDATE incidents SET status='resolved'")
    assert jobs.claim() is None
    assert jobs.get(retry["id"])["status"] == "cancelled"


@pytest.fixture
async def stop_worker(monkeypatch):
    stop = None
    polls = 0

    def capture_stop(sig, callback):
        nonlocal stop
        stop = callback

    async def tick(waiter, timeout):
        nonlocal polls
        waiter.close()
        polls += 1
        assert polls < 12
        await asyncio.sleep(0)

    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", capture_stop)
    monkeypatch.setattr(asyncio, "wait_for", tick)
    return lambda: stop()


async def test_non_lock_heartbeat_fault_propagates(worker, monkeypatch, stop_worker):
    def fail(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(worker.store, "set", fail)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        await worker.serve()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_outcome_write_settles_before_next_claim(worker, monkeypatch, cancel, stop_worker):
    ref = worker.jobs.enqueue_automatic()[0]["id"]
    original_update = worker.jobs.update
    original_claim = worker.jobs.claim
    claimed = False

    def fail_outcome(ref, state, **values):
        if state == "blocked":
            raise sqlite3.OperationalError("disk I/O error")
        original_update(ref, state, **values)

    async def fail_build(job):
        worker.jobs.update(ref, "coding")
        if cancel:
            worker.jobs.cancel(ref)
        raise ValueError("failed checks")

    def claim():
        nonlocal claimed
        if claimed:
            assert worker.jobs.get(ref)["status"] == ("cancelled" if cancel else "interrupted")
            stop_worker()
        claimed = True
        return original_claim()

    original_settle = worker.jobs.settle_interrupted
    attempts = 0

    def settle(job_ref):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            error = sqlite3.OperationalError("database busy")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        original_settle(job_ref)

    monkeypatch.setattr(worker.jobs, "settle_interrupted", settle)
    monkeypatch.setattr(worker.jobs, "update", fail_outcome)
    monkeypatch.setattr(worker.jobs, "claim", claim)
    monkeypatch.setattr(worker, "build", fail_build)
    await worker.serve()
    assert attempts == 2


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED])
async def test_locked_heartbeat_does_not_interrupt_build(worker, monkeypatch, code, stop_worker):
    ref = worker.jobs.enqueue_automatic()[0]["id"]
    beats = 0
    ready = asyncio.Event()

    def heartbeat(key, now):
        nonlocal beats
        beats += 1
        if beats == 2:
            error = sqlite3.OperationalError("database busy")
            error.sqlite_errorcode = code
            raise error
        if beats == 3:
            ready.set()
        if beats == 4:
            stop_worker()

    async def build(job):
        worker.jobs.update(ref, "coding")
        await ready.wait()
        worker.jobs.update(ref, "blocked", summary="No code change")

    monkeypatch.setattr(worker.store, "set", heartbeat)
    monkeypatch.setattr(worker, "build", build)
    await worker.serve()
    assert beats == 4
    assert worker.jobs.get(ref)["status"] == "blocked"


@pytest.fixture
def saved_pr(worker, monkeypatch):
    job = worker.jobs.enqueue_automatic()[0]
    url = "https://github.com/owner/web/pull/42"
    worker.jobs.update(job["id"], "pr_open", pr_url=url)
    response = {
        "url": url,
        "state": "CLOSED",
        "mergedAt": None,
        "isCrossRepository": False,
        "headRefName": job["branch"],
        "baseRefName": "main",
    }
    calls = []

    async def read_only(argv, **kwargs):
        calls.append(argv)
        assert argv[:7] == ["gh", "pr", "view", url, "--repo", "owner/web", "--json"]
        assert kwargs["timeout"] <= 10
        return json.dumps(response)

    monkeypatch.setattr("opswatch.repairs.run", read_only)
    return job["id"], response, calls


async def test_merged_receipt_and_deployment_tracking_survive_brief_locks(
    worker, saved_pr, transient_writer, monkeypatch
):
    ref, response, calls = saved_pr
    response.update(
        state="MERGED",
        mergedAt="2026-12-20T10:00:00Z",
        mergeCommit={"oid": "d" * 40},
        headRefOid="c" * 40,
    )
    save = worker._save_pr_status

    def save_then_lock(*args):
        saved = save(*args)
        assert saved
        transient_writer(worker.store)
        return saved

    monkeypatch.setattr(worker, "_save_pr_status", save_then_lock)
    transient_writer(worker.store)
    async with asyncio.timeout(5):
        await worker.reconcile_pr()
    job = worker.jobs.get(ref)
    assert len(calls) == 1
    assert job["status"] == "merged"
    assert job["merged_at"] > 0
    assert job["merge_commit_sha"] == "d" * 40
    assert job["merged_head_sha"] == "c" * 40
    assert (
        worker.store.db.execute(
            "SELECT count(*) FROM repair_verifications WHERE repair_id=?", (ref,)
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("merged", [False, True])
async def test_reconcile_pr_keeps_dedup_and_tracks_reopening(worker, saved_pr, merged):
    ref, response, calls = saved_pr
    if merged:
        response.update(state="MERGED", mergedAt="2026-12-20T10:00:00Z")
    await worker.reconcile_pr()
    assert worker.jobs.get(ref)["status"] == ("merged" if merged else "closed")
    assert worker.jobs.enqueue("OW-0001", "owner")["id"] == ref
    assert worker.jobs.enqueue_automatic() == []
    assert len(calls) == 1
    response.update(state="OPEN", mergedAt=None)
    await worker.reconcile_pr()
    assert worker.jobs.get(ref)["status"] == ("merged" if merged else "pr_open")
    assert len(calls) == (1 if merged else 2)


@pytest.mark.parametrize("mapped", [True, False])
async def test_legacy_pr_tracking_is_read_only_and_still_requires_the_original_mapping(
    worker, saved_pr, mapped
):
    ref, _, calls = saved_pr
    with worker.store.db as db:
        db.execute("UPDATE repair_jobs SET payload=json_remove(payload,'$.destination','$.uses_mapping')")
    if not mapped:
        worker.config.targets[0].repair_repo = "api"
    await worker.reconcile_pr()
    assert bool(calls) == mapped
    assert worker.jobs.get(ref)["status"] == ("closed" if mapped else "pr_open")
    with pytest.raises(ValueError, match="destination|Open or merged"):
        await worker.retry_reviewed(ref)
    assert len(worker.jobs.list()) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://github.com/owner/web/pull/41"},
        {"headRefName": "other"},
        {"baseRefName": "other"},
        {"isCrossRepository": True},
        {"state": "MERGED"},
        {"mergedAt": "2026-12-20T10:00:00Z"},
        {"state": "UNKNOWN"},
    ],
)
async def test_reconciliation_ignores_unverified_github_results(worker, saved_pr, change):
    ref, response, _ = saved_pr
    response.update(change)
    await worker.reconcile_pr()
    assert worker.jobs.get(ref)["status"] == "pr_open"


@pytest.mark.parametrize(
    "change",
    [
        {"pr_url": "https://github.com/owner/web/pull/1?foo=2"},
        {"pr_url": "https://github.com/owner/api/pull/1"},
        {"pr_url": "https://example.com/owner/web/pull/1"},
        {"destination": ["owner/api", "main"]},
        {"branch": "main"},
    ],
)
async def test_reconciliation_never_uses_untrusted_destination(worker, saved_pr, change):
    ref, _, calls = saved_pr
    worker.jobs.update(ref, "pr_open", **change)
    await worker.reconcile_pr()
    assert not calls


async def test_closed_retry_refuses_reopening_or_unavailable_github(worker, saved_pr, monkeypatch, caplog):
    ref, response, _ = saved_pr
    await worker.reconcile_pr()
    response["state"] = "OPEN"
    with pytest.raises(ValueError, match="closed and unmerged"):
        await worker.retry_reviewed(ref)

    async def fail(*args, **kwargs):
        raise RuntimeError("private response")

    monkeypatch.setattr("opswatch.repairs.run", fail)
    await worker.reconcile_pr()
    with pytest.raises(ValueError, match="closed and unmerged"):
        await worker.retry_reviewed(ref)
    assert "private response" not in caplog.text
    assert len(worker.jobs.list()) == 1
    assert worker.jobs.get(ref)["status"] == "closed"


@pytest.mark.parametrize("reopen", ["before_push", "after_push", "never"])
async def test_closed_retry_rechecks_before_each_publication_step(worker, saved_pr, monkeypatch, reopen):
    ref, _, calls = saved_pr
    await worker.reconcile_pr()
    retry = await worker.retry_reviewed(ref)
    assert retry["prior_pr"] == ref
    assert len(calls) == 2
    with pytest.raises(ValueError, match=retry["id"]):
        await worker.retry_reviewed(ref)
    checks = []

    async def status(job):
        assert job["id"] == ref
        phase = "after_push" if checks else "before_push"
        checks.append(phase)
        return "pr_open" if reopen == phase else "closed"

    monkeypatch.setattr(worker, "_remote_pr_status", status)
    result, commands = await run_job(worker, monkeypatch, worker.jobs.claim())
    assert any("push" in command for command in commands) == (reopen != "before_push")
    assert any("create" in command for command in commands) == (reopen == "never")
    assert (
        result["status"]
        == {
            "before_push": "blocked",
            "after_push": "interrupted",
            "never": "pr_open",
        }[reopen]
    )


@pytest.fixture
async def closed_chain(worker, saved_pr, monkeypatch):
    first, response, _ = saved_pr
    await worker.reconcile_pr()
    retry = await worker.retry_reviewed(first)
    second = retry["id"]
    remote = {first: response.copy()}
    reads = []

    async def view(argv, **kwargs):
        assert argv[:3] == ["gh", "pr", "view"]
        ref = next(ref for ref, pr in remote.items() if pr["url"] == argv[3])
        reads.append(ref)
        return json.dumps(remote[ref])

    published, _ = await run_job(worker, monkeypatch, worker.jobs.claim(), view_pr=view)
    assert published["status"] == "pr_open"
    remote[second] = dict(response, url=published["pr_url"], headRefName=retry["branch"])
    with pytest.raises(ValueError, match="Open or merged"):
        await worker.retry_reviewed(second)
    with pytest.raises(ValueError, match=second):
        await worker.retry_reviewed(first)
    monkeypatch.setattr("opswatch.repairs.run", view)
    await worker.reconcile_pr()
    assert worker.jobs.get(second)["status"] == "closed"
    assert worker.jobs.get(first)["retried_by"] == second
    assert worker.jobs.enqueue_automatic() == []
    assert worker.jobs.enqueue("OW-0001", "owner")["id"] == second
    reads.clear()
    return first, second, remote, reads, view


@pytest.mark.parametrize("reopen", ["request", "before_push", "after_push", "never", "unreadable"])
async def test_latest_closed_retry_revalidates_entire_chain(worker, monkeypatch, closed_chain, reopen):
    first, second, remote, reads, view = closed_chain
    if reopen in {"request", "unreadable"}:
        remote[first]["state"] = "OPEN" if reopen == "request" else "UNKNOWN"
        with pytest.raises(ValueError, match="closed and unmerged"):
            await worker.retry_reviewed(second)
        assert len(worker.jobs.list()) == 2
        return
    retry = await worker.retry_reviewed(second)
    assert retry["retry_of"] == retry["prior_pr"] == second
    assert reads == [first, second]

    def observe(argv, kwargs):
        if (reopen == "before_push" and "commit-tree" in argv) or (reopen == "after_push" and "push" in argv):
            remote[first]["state"] = "OPEN"

    result, commands = await run_job(worker, monkeypatch, worker.jobs.claim(), observe=observe, view_pr=view)
    assert any("push" in cmd for cmd in commands) == (reopen != "before_push")
    assert any("create" in cmd for cmd in commands) == (reopen == "never")
    if reopen == "never":
        assert reads == [first, second] * 3
        assert result["status"] == "pr_open"
    else:
        assert result["status"] == ("interrupted" if reopen == "after_push" else "blocked")


@pytest.mark.parametrize("bad_link", ["retry_of", "retried_by", "prior_pr", "destination"])
async def test_invalid_chain_refused_before_remote_reads(worker, closed_chain, bad_link):
    first, second, _, reads, _ = closed_chain
    if bad_link == "retried_by":
        worker.jobs.update(first, "closed", retried_by=first)
    else:
        worker.jobs.update(second, "closed", **{bad_link: second})
    with pytest.raises(ValueError, match="history"):
        await worker.retry_reviewed(second)
    assert reads == []
    assert len(worker.jobs.list()) == 2


@pytest.mark.parametrize("delivered", [False, True])
async def test_review_link_does_not_change_prior_notification(worker, saved_pr, delivered):
    first, _, _ = saved_pr
    await worker.reconcile_pr()
    sent = []

    class Bot:
        async def send(self, message, markup):
            sent.append(message)

    if delivered:
        await worker.notify_pending(Bot())
    before = worker.jobs.get(first)
    await worker.retry_reviewed(first)
    after = worker.jobs.get(first)
    assert (after["updated"], after["notified"]) == (before["updated"], before["notified"])
    await worker.notify_pending(Bot())
    assert sum(first in message for message in sent) == 1


async def test_chain_change_during_last_remote_read_prevents_push(worker, monkeypatch, closed_chain):
    first, second, _, _, view = closed_chain
    await worker.retry_reviewed(second)

    async def changed(argv, **kwargs):
        result = await view(argv, **kwargs)
        if argv[3] == worker.jobs.get(second)["pr_url"]:
            worker.jobs.update(first, "closed", pr_url="https://github.com/owner/web/pull/900")
        return result

    result, commands = await run_job(worker, monkeypatch, worker.jobs.claim(), view_pr=changed)
    assert result["status"] == "blocked"
    assert not any("push" in cmd or "create" in cmd for cmd in commands)


async def test_interrupted_retry_retains_every_predecessor(worker, closed_chain):
    first, second, _, reads, _ = closed_chain
    retry = await worker.retry_reviewed(second)
    worker.jobs.claim()
    worker.jobs.recover_interrupted()
    reads.clear()
    reviewed = await worker.retry_reviewed(retry["id"])
    assert reviewed["retry_of"] == retry["id"]
    assert reviewed["prior_pr"] == second
    assert reads == [first, second]


@pytest.mark.parametrize("start", ["closed", "interrupted"])
@pytest.mark.parametrize("ending", ["blocked", "validation", "owner_cancelled", "disabled"])
async def test_failed_reviewed_retries_allow_only_latest_owner_review(worker, monkeypatch, start, ending):
    jobs = worker.jobs
    worker.config.repair.auto_fix_cooldown_seconds = 0
    first = jobs.enqueue("OW-0001", "owner")["id"]
    reads = []

    async def status(job):
        reads.append(job["id"])
        return "closed"

    monkeypatch.setattr(worker, "_remote_pr_status", status)
    if start == "closed":
        jobs.update(first, "closed", pr_url="https://github.com/owner/web/pull/42")
    else:
        jobs.claim()
        jobs.recover_interrupted()
    previous = first
    for _ in range(2):
        retry = await worker.retry_reviewed(previous)
        ref = retry["id"]
        assert jobs.enqueue("OW-0001", "owner")["id"] == ref
        assert retry["retry_of"] == previous
        if ending == "owner_cancelled":
            jobs.cancel(ref)
        elif ending == "disabled":
            worker.config.targets[0].enabled = False
            assert jobs.claim() is None
            worker.config.targets[0].enabled = True
        else:
            jobs.claim()
            if ending == "validation":
                jobs.update(ref, "validating")
            jobs.update(ref, "blocked", error="Required checks failed")
        assert jobs.get(ref)["status"] == ("blocked" if ending in {"blocked", "validation"} else "cancelled")
        assert not reviewable_outcome(jobs.get(previous))
        assert reviewable_outcome(jobs.get(ref))
        with pytest.raises(ValueError, match=ref):
            await worker.retry_reviewed(previous)
        with pytest.raises(ValueError, match="Review the latest repair locally before retrying"):
            jobs.enqueue("OW-0001", "owner")
        assert jobs.enqueue_automatic() == []
        previous = ref

    latest = await worker.retry_reviewed(previous)
    result, commands = await run_job(worker, monkeypatch, jobs.claim())
    assert result["id"] == latest["id"] and result["status"] == "pr_open"
    assert any("push" in command for command in commands)
    assert reads == ([first] * 5 if start == "closed" else [])
    assert jobs.enqueue("OW-0001", "owner")["id"] == latest["id"]
    # Earlier blocked links can now be superseded aliases of the newly published PR.
    jobs.update(latest["id"], "closed")
    with pytest.raises(ValueError, match="Daily"):
        await worker.retry_reviewed(latest["id"])
    worker.config.repair.max_per_day = 5
    assert (await worker.retry_reviewed(latest["id"]))["prior_pr"] == latest["id"]


@pytest.mark.parametrize("ending", ["blocked", "cancelled"])
async def test_failed_reviewed_retry_cannot_bypass_reopened_or_unverified_pr(worker, saved_pr, ending):
    first, response, _ = saved_pr
    await worker.reconcile_pr()
    second = await worker.retry_reviewed(first)
    worker.jobs.update(second["id"], ending)
    for state in ("OPEN", "MERGED", "UNKNOWN"):
        response["state"] = state
        with pytest.raises(ValueError, match="closed and unmerged"):
            await worker.retry_reviewed(second["id"])
    assert len(worker.jobs.list()) == 2


@pytest.mark.parametrize("ending", ["blocked", "cancelled"])
@pytest.mark.parametrize("field", ["commit_sha", "pr_url", "changed_files"])
async def test_uncertain_failure_never_permits_manual_or_automatic_queue(worker, ending, field):
    worker.config.repair.auto_fix_cooldown_seconds = 0
    jobs = worker.jobs
    first = jobs.enqueue("OW-0001", "owner")["id"]
    jobs.update(first, ending, **{field: ["file.py"] if field == "changed_files" else "uncertain"})
    assert not reviewable_outcome(jobs.get(first))
    with pytest.raises(ValueError, match="Publication"):
        await worker.retry_reviewed(first)
    with pytest.raises(ValueError, match="locally"):
        jobs.enqueue("OW-0001", "owner")
    assert jobs.enqueue_automatic() == []


@pytest.mark.parametrize("ending", ["blocked", "cancelled"])
async def test_standalone_failed_attempt_allows_manual_fix_or_reviewed_retry(worker, ending):
    jobs = worker.jobs
    first = jobs.enqueue("OW-0001", "owner")["id"]
    jobs.update(first, ending)
    second = jobs.enqueue("OW-0001", "owner")
    assert second["id"] != first
    jobs.update(second["id"], ending)
    retry = await worker.retry_reviewed(second["id"])
    assert retry["retry_of"] == second["id"]
    assert jobs.claim()["id"] == retry["id"]


async def test_review_correction_rechecks_new_tree_and_repeats_both_reviews(worker, monkeypatch):
    jobs = worker.jobs
    jobs.enqueue("OW-0001", "owner")
    prompts = []

    def observe(argv, options):
        if argv[0] == "codex":
            prompts.append(options["stdin"])
            if "read-only" in argv:
                assert jobs.get("RF-0001")["status"] == "reviewing"

    result, calls = await run_job(
        worker,
        monkeypatch,
        jobs.claim(),
        observe=observe,
        revised=True,
        review_results=iter([CHANGE, PASS, PASS, PASS]),
    )
    assert result["status"] == "pr_open", result
    assert result["reviewed_tree"] == "d" * 40
    assert [r["round"] for r in result["reviews"]] == [1, 1, 2, 2]
    assert result["review_round"] == 2
    assert [argv[0] for argv in calls if argv[0] in {"lint", "test"}] == ["lint", "test"] * 2
    assert len(prompts) == 6
    assert prompts[1] != prompts[2]
    assert prompts[4] != prompts[5]
    assert "b" * 40 in prompts[1]
    assert "d" * 40 in prompts[4]
    assert "app.py:8" in prompts[3]
    assert "private-value" not in str(result)
    assert "app.py:8" not in prompts[4]
    assert "app.py:8" not in prompts[5]
    assert sum("push" in argv for argv in calls) == 1


@pytest.mark.parametrize(
    ("reports", "revised", "rounds", "writers"),
    [
        ([PASS, CHANGE, PASS, CHANGE], True, 2, 2),
        ([CHANGE, PASS], False, 1, 2),
        ([PASS, {"verdict": "pass"}], False, 1, 1),
        ([PASS, TimeoutError()], False, 1, 1),
        (
            [PASS, {"verdict": "blocked", "summary": "Cannot verify the behavior", "findings": []}],
            False,
            1,
            1,
        ),
    ],
)
async def test_review_never_publishes_incomplete_or_unresolved_findings(
    worker, monkeypatch, reports, revised, rounds, writers
):
    worker.jobs.enqueue("OW-0001", "owner")
    result, calls = await run_job(
        worker, monkeypatch, worker.jobs.claim(), revised=revised, review_results=iter(reports)
    )
    assert result["status"] == "blocked", result
    assert result["review_round"] == rounds
    assert sum("workspace-write" in argv for argv in calls) == writers
    assert sum("read-only" in argv for argv in calls) == rounds * 2
    assert not any("push" in argv or "commit-tree" in argv or "create" in argv for argv in calls)


def test_publication_checkpoint_requires_two_current_reviews_of_this_tree(worker):
    jobs = worker.jobs
    jobs.enqueue("OW-0001", "owner")
    job = jobs.claim()
    good = [dict(PASS, role=role, round=1) for role in ("bugs", "quality")]
    for reports, attempt, tree in [
        (good[:1], 1, "a"),
        (good, 2, "a"),
        (good, 1, "b"),
        ([good[0]] * 2, 1, "a"),
    ]:
        jobs.update(job["id"], "reviewing", reviews=reports, review_round=attempt, reviewed_tree=tree)
        with pytest.raises(ValueError, match="Both reviews"):
            jobs.checkpoint(job, publish={"reviewed_tree": "a"})
    assert jobs.get(job["id"])["status"] == "reviewing"
    jobs.recover_interrupted()
    assert jobs.get(job["id"])["interrupted_phase"] == "reviewing"
