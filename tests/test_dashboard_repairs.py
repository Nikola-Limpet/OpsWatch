import re

import httpx
import pytest

from opswatch.config import Config
from opswatch.dashboard import application
from opswatch.repairs import Repairs
from opswatch.storage import Store
from opswatch.types import Observation


@pytest.fixture
def repair_dashboard(tmp_path):
    config = Config.model_validate(
        {
            "data_dir": str(tmp_path),
            "repair": {
                "enabled": True,
                "repositories": [{"id": "web", "github": "owner/web", "checks": [["true"]]}],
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
    item = store.observe(
        Observation(
            "web",
            "error",
            "application error",
            False,
            "Unhandled error",
            {"message": "TypeError: missing customer.id at src/order.ts:12"},
            immediate=True,
        ),
        config,
    )
    yield config, store, item
    store.close()


async def action_headers(client):
    page = await client.get("/")
    token = re.search(r'name="opswatch-csrf" content="([^"]+)"', page.text)
    assert token, "The dashboard must provide its local action token"
    return {"Origin": "http://localhost", "X-OpsWatch-CSRF": token[1]}


async def test_standalone_pr_review_uses_protected_local_queue(repair_dashboard):
    config, store, _ = repair_dashboard
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        headers = await action_headers(client)
        payload = {"repository": "web", "number": 17}
        assert (await client.post("/api/reviews", json=payload)).status_code == 403
        unsafe = {**headers, "Origin": "http://elsewhere.example"}
        assert (await client.post("/api/reviews", headers=unsafe, json=payload)).status_code == 403
        assert (await client.post("/api/reviews", headers=headers, content=b" " * 257)).status_code == 413
        for invalid in [
            [],
            {"repository": "web"},
            {**payload, "command": "push"},
            {**payload, "repository": "owner/web"},
            *[{**payload, "number": value} for value in (True, "17", 1.5, -1, 0, 1_000_000_000)],
        ]:
            response = await client.post("/api/reviews", headers=headers, json=invalid)
            assert response.status_code == 400
        unknown = await client.post("/api/reviews", headers=headers, json={**payload, "repository": "other"})
        assert unknown.status_code == 409
        before = (await client.get("/api/snapshot")).json()
        assert before["pr_reviews"] == []
        assert before["review_repositories"] == [{"id": "web", "github": "owner/web"}]
        for _ in range(2):
            response = await client.post("/api/reviews", headers=headers, json=payload)
            assert response.status_code == 202
            assert response.json()["id"] == "PR-0001"
        data = (await client.get("/api/snapshot")).json()
        assert len(data["pr_reviews"]) == 1
        assert data["pr_reviews"][0]["pr_url"] == "https://github.com/owner/web/pull/17"
        assert data["pr_reviews"][0]["status"] == "queued"
        assert Repairs(config, store).list() == []


def test_public_repair_exposes_review_evidence_and_only_a_check_count(repair_dashboard):
    from opswatch.dashboard import snapshot

    config, store, item = repair_dashboard
    jobs = Repairs(config, store)
    job = jobs.enqueue(item["ref"], "owner")
    review = {
        "role": "bugs",
        "round": 1,
        "verdict": "changes_requested",
        "summary": "Incorrect total",
        "findings": ["cart.py:4 adds the quantity. token=private-value"],
        "local_report": "/private/review.json",
    }
    jobs.update(
        job["id"],
        "reviewing",
        reviews=[review],
        review_round=1,
        checks=["test --config /private/settings", "run /private/check"],
    )
    view = snapshot(config)["repairs"][0]
    assert view["review_round"] == 1
    assert view["check_count"] == 2
    assert "checks" not in view
    assert "private" not in str(view)
    assert view["reviews"][0]["findings"] == ["cart.py:4 adds the quantity. token=[redacted]"]
    jobs.update(job["id"], "pr_open", commit_sha="a" * 40)
    assert snapshot(config)["repairs"][0]["commit_sha"] == "a" * 40


def test_validation_error_survives_an_optimistic_agent_summary(repair_dashboard, monkeypatch):
    from opswatch.dashboard import snapshot

    config, store, item = repair_dashboard
    monkeypatch.setenv("DEMO_PRIVATE_TOKEN", "secret-value-for-test")
    jobs = Repairs(config, store)
    job = jobs.enqueue(item["ref"], "test")
    jobs.update(job["id"], "validating", summary="Fixed the error")
    jobs.update(job["id"], "blocked", failed_check="Check 2 of 3", error="Test failed secret-value-for-test")
    record = snapshot(config)["repairs"][0]
    assert record["blocked_phase"] == "validating"
    assert record["failed_check"] == "Check 2 of 3"
    assert record["error"] == "Test failed [redacted]"
    assert "secret-value-for-test" not in str(record)
    assert "worktree" not in record and "checks" not in record


@pytest.mark.parametrize("state", ["blocked", "cancelled", "interrupted"])
def test_public_retry_hint_keeps_publication_data_private(repair_dashboard, state):
    from opswatch.dashboard import public_repair

    config, store, item = repair_dashboard
    job = Repairs(config, store).enqueue(item["ref"], "owner")
    job.update(status=state, retry_of="RF-0001")
    if state == "interrupted":
        job["interrupted_phase"] = "preparing"
    assert public_repair(job)["reviewable"]
    for field in ("commit_sha", "retried_by"):
        public = public_repair({**job, field: "uncertain"})
        assert public["reviewable"] is False
        assert "commit_sha" not in public and "destination" not in public


@pytest.mark.parametrize("status", ["blocked", "cancelled"])
@pytest.mark.parametrize("newer", [True, False])
def test_older_unpublished_failures_do_not_hide_an_allowed_fix(repair_dashboard, status, newer):
    from opswatch.dashboard import public_repair, snapshot

    config, store, item = repair_dashboard
    jobs = Repairs(config, store)
    legacy = jobs.enqueue(item["ref"], "owner")
    jobs.update(legacy["id"], status)
    with store.db:
        store.db.execute("UPDATE repair_jobs SET payload=json_remove(payload, '$.destination')")
    old = jobs.get(legacy["id"])
    assert "destination" not in old
    assert "legacy_destination" not in public_repair(old)
    if newer:
        next_job = jobs.enqueue(item["ref"], "owner")
        jobs.update(next_job["id"], "blocked", blocked_phase="validating")
    attempts = snapshot(config)["repairs"]
    assert len(attempts) == (2 if newer else 1)
    assert all("legacy_destination" not in row for row in attempts)
    assert all("reviewable" not in row for row in attempts)
    fresh = jobs.enqueue(item["ref"], "dashboard")
    assert fresh["status"] == "queued"
    assert fresh["id"] not in {row["id"] for row in attempts}


@pytest.mark.parametrize("key", ["commit_sha", "retry_of", "prior_pr", "changed_files", "checks"])
def test_uncertain_older_blocked_attempt_still_refuses_an_ordinary_fix(repair_dashboard, key):
    from opswatch.dashboard import public_repair

    config, store, item = repair_dashboard
    jobs = Repairs(config, store)
    legacy = jobs.enqueue(item["ref"], "owner")
    jobs.update(legacy["id"], "blocked", **{key: "previous"})
    with store.db:
        store.db.execute("UPDATE repair_jobs SET payload=json_remove(payload, '$.destination')")
    public = public_repair(jobs.get(legacy["id"]))
    assert public["legacy_destination"]
    assert public["reviewable"] is False
    with pytest.raises(ValueError, match="locally"):
        jobs.enqueue(item["ref"], "dashboard")


def test_legacy_failure_diagnostics_stay_local(repair_dashboard):
    from opswatch.dashboard import public_repair

    config, store, item = repair_dashboard
    job = Repairs(config, store).enqueue(item["ref"], "owner")
    job.pop("destination")
    job.update(
        status="interrupted",
        failed_check="python /private/check --flag sensitive",
        error="/private/check exited 42: sensitive",
    )
    public = public_repair(job)
    assert public["legacy_destination"]
    assert "sensitive" not in str(public) and "/private" not in str(public)
    assert "inspect locally" in public["failed_check"]


async def test_agent_work_includes_jobs_outside_incident_history(repair_dashboard):
    config, store, item = repair_dashboard
    jobs = Repairs(config, store)
    job = jobs.enqueue(item["ref"], "test")
    jobs.update(job["id"], "pr_open", pr_url="https://github.com/owner/web/pull/1")
    with store.db:
        store.db.execute("UPDATE incidents SET status='resolved',updated=1 WHERE id=?", (item["id"],))
        store.db.executemany(
            "INSERT INTO incidents (target,key,kind,severity,title,evidence,status,opened,updated) "
            "VALUES ('web',?,'availability','warning','Recovered','{}','resolved',?,?)",
            [(f"past-{n}", n + 100, n + 100) for n in range(205)],
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        data = (await client.get("/api/snapshot")).json()
        assert item["ref"] not in {i["ref"] for i in data["incidents"]}
        assert data["repairs"][0]["id"] == job["id"]
        assert data["repairs"][0]["service"] == "Web"
        assert data["repairs"][0]["title"] == "Unhandled error"
        assert data["repair_incidents"][0]["ref"] == item["ref"]
        config.targets[0].enabled = False
        assert (await client.get("/api/snapshot")).json()["repairs"] == []


async def test_start_fix_queues_once_and_exposes_only_public_job_fields(repair_dashboard):
    config, store, item = repair_dashboard
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        headers = await action_headers(client)
        response = await client.post(f"/api/incidents/{item['ref']}/fix", headers=headers)
        assert response.status_code == 202
        job = response.json()
        assert job["id"] == "RF-0001" and job["status"] == "queued"
        assert set(job) == {"id", "incident", "status", "summary", "pr_url", "updated"}
        again = await client.post(f"/api/incidents/{item['ref']}/fix", headers=headers)
        assert again.json()["id"] == job["id"]
        assert len(Repairs(config, store).list()) == 1
        assert Repairs(config, store).get(job["id"])["requested_by"] == "dashboard"
        data = (await client.get("/api/snapshot")).json()
        assert data["repairs"][0]["id"] == job["id"]
        assert data["incidents"][0]["repair"]["available"] is True


@pytest.mark.parametrize("violation", ["missing-token", "wrong-token", "cross-origin", "missing-origin"])
async def test_untrusted_action_cannot_create_a_repair(repair_dashboard, violation):
    config, store, item = repair_dashboard
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        headers = await action_headers(client)
        if violation == "missing-token":
            headers.pop("X-OpsWatch-CSRF")
        elif violation == "wrong-token":
            headers["X-OpsWatch-CSRF"] = "incorrect"
        elif violation == "cross-origin":
            headers["Origin"] = "https://untrusted.example.com"
        else:
            headers.pop("Origin")
        response = await client.post(f"/api/incidents/{item['ref']}/fix", headers=headers)
        assert response.status_code == 403
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='repair_jobs'").fetchone()


@pytest.mark.parametrize("reason", ["monitoring", "security", "unmapped", "disabled", "repairs-off"])
async def test_unavailable_fix_has_an_explanation_and_cannot_queue(repair_dashboard, reason):
    config, store, item = repair_dashboard
    if reason in {"monitoring", "security"}:
        with store.db:
            store.db.execute("UPDATE incidents SET kind=? WHERE id=?", (reason, item["id"]))
    elif reason == "unmapped":
        config.targets[0].repair_repo = None
    elif reason == "disabled":
        config.targets[0].enabled = False
    else:
        config.repair.enabled = False
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        headers = await action_headers(client)
        response = await client.post(f"/api/incidents/{item['ref']}/fix", headers=headers)
        assert response.status_code == (404 if reason == "disabled" else 409)
        assert response.json()["error"]
        data = (await client.get("/api/snapshot")).json()
        if reason != "disabled":
            capability = data["incidents"][0]["repair"]
            assert capability["available"] is False and capability["reason"]
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='repair_jobs'").fetchone()


async def test_daily_budget_error_leaves_existing_jobs_unchanged(repair_dashboard):
    config, store, item = repair_dashboard
    jobs = Repairs(config, store)
    first = jobs.enqueue(item["ref"], "owner")
    jobs.update(first["id"], "blocked")
    config.repair.max_per_day = 1
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        response = await client.post(
            f"/api/incidents/{item['ref']}/fix", headers=await action_headers(client)
        )
        assert response.status_code == 409
        assert "limit" in response.json()["error"].lower()
    assert len(jobs.list()) == 1


async def test_older_draft_pr_remains_visible_after_other_incidents_receive_repairs(repair_dashboard):
    config, store, item = repair_dashboard
    config.repair.max_per_day = 100
    jobs = Repairs(config, store)
    first = jobs.enqueue(item["ref"], "owner")
    jobs.update(first["id"], "pr_open", pr_url="https://github.com/owner/web/pull/1")
    for number in range(21):
        other = store.observe(
            Observation(
                "web", f"error-{number}", "application error", False, "Other error", {}, immediate=True
            ),
            config,
        )
        job = jobs.enqueue(other["ref"], "owner")
        jobs.update(job["id"], "blocked")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        data = (await client.get("/api/snapshot")).json()
    saved = next((job for job in data["repairs"] if job["incident"] == item["ref"]), None)
    assert saved and saved["status"] == "pr_open"
    assert saved["pr_url"] == "https://github.com/owner/web/pull/1"


async def test_scan_api_accepts_only_configured_repository_ids_and_deduplicates(repair_dashboard):
    config, store, _ = repair_dashboard
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(config)), base_url="http://localhost"
    ) as client:
        headers = await action_headers(client)
        body = {"repository": "web"}
        assert (await client.post("/api/scans", json=body)).status_code == 403
        for invalid in [
            [],
            {},
            {"repository": "../file"},
            {**body, "path": "local"},
            {**body, "ref": "main"},
        ]:
            assert (await client.post("/api/scans", headers=headers, json=invalid)).status_code == 400
        other = await client.post("/api/scans", headers=headers, json={"repository": "other"})
        assert other.status_code == 409
        for _ in range(2):
            result = await client.post("/api/scans", headers=headers, json=body)
            assert result.status_code == 202
            assert result.json()["id"] == "SC-0001"
        data = (await client.get("/api/snapshot")).json()
        assert data["repository_scans"] == [result.json()]
        assert not data["pr_reviews"] and not Repairs(config, store).list()
