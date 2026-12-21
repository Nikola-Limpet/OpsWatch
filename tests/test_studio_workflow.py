"""Run the three Studio roles through the real relay, bridge, queue and saved history."""

import asyncio
import json
import sqlite3
import time
from uuid import uuid4

import httpx
import pytest
from test_cloud_store import MemoryRelay

from opswatch.agent import Agent
from opswatch.cloud_bridge import CloudBridge
from opswatch.cloud_relay import application
from opswatch.config import Config, Target
from opswatch.storage import Store
from opswatch.studio import Studio, StudioWorker
from opswatch.types import Observation

ORIGIN = "https://dashboard.example"


@pytest.fixture
async def studio_relay(tmp_path):
    config = Config(
        data_dir=str(tmp_path),
        targets=[Target(id="shop", name="Shop", kind="http", url="https://shop.example")],
    )
    store = Store(config.data_dir)
    store.set("heartbeat", time.time())
    store.observe(
        Observation(
            "shop", "http", "availability", False, "Checkout failed", {"status": 503}, immediate=True
        ),
        config,
    )
    relay = MemoryRelay(clock=time.time)
    app = application(relay, "bridge-test", "csrf-test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as http:
        bridge = CloudBridge(
            config,
            store,
            url=ORIGIN,
            token="bridge-test",
            bypass_token="",
            client=http,
            publish_icons=False,
            anonymous_transport=httpx.MockTransport(lambda _: httpx.Response(403)),
        )
        assert await bridge.sync_once()
        yield http, bridge, StudioWorker(config)
    store.close()


async def deliver(http, bridge, action, payload, *, duplicate=False):
    identity = str(uuid4())
    headers = {"Origin": ORIGIN, "X-OpsWatch-CSRF": "csrf-test", "X-OpsWatch-Request-ID": identity}
    for _ in range(2 if duplicate else 1):
        response = await http.post(
            "/api/studio/actions", json={"action": action, "payload": payload}, headers=headers
        )
        assert response.status_code == 202
        assert response.json() == {"command_id": identity}
    assert await bridge.sync_once()
    receipt = (await http.get(f"/api/commands/{identity}")).json()
    assert receipt["state"] == "done", receipt.get("error")
    return receipt["result"]


async def test_role_outputs_survive_bridge_delivery_and_explicit_review(studio_relay, monkeypatch):
    http, bridge, worker = studio_relay
    scope = {"kind": "service", "id": "shop"}
    prompts = []

    async def invoke(self, prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return "Confirmed a 503 in OW-0001."
        if len(prompts) == 2:
            return "The scoped report records the checkout failure."
        return json.dumps(
            {
                "summary": "Check checkout after deployments.",
                "problems": [
                    {
                        "title": "Checkout check",
                        "summary": "A checkout request failed.",
                        "priority": "high",
                        "validation": "An end-to-end checkout check passes.",
                        "evidence_refs": ["OW-0001"],
                    }
                ],
            }
        )

    monkeypatch.setattr(Agent, "invoke", invoke)
    investigation = await deliver(
        http, bridge, "incident_investigate", {"incident_ref": "OW-0001"}, duplicate=True
    )
    assert investigation["session"]["scope"] == scope
    assert await worker.run_once()
    session = await deliver(http, bridge, "session_read", {"session_id": investigation["session"]["id"]})
    assert session["jobs"][0]["status"] == "succeeded"
    assert "Confirmed a 503" in session["messages"][-1]["content"]
    assert session["session"]["active_job_id"] is None

    queued = await deliver(http, bridge, "report_create", {"scope": scope, "period": "day"})
    assert await worker.run_once()
    report_id = queued["report"]["id"]
    report = (await deliver(http, bridge, "report_read", {"report_id": report_id}))["report"]
    assert report["status"] == "succeeded" and "scoped report" in report["content"]
    assert report["scope"] == scope

    review = await deliver(http, bridge, "improvement_create", {"scope": scope, "report_id": report_id})
    assert await worker.run_once()
    history = await deliver(http, bridge, "session_read", {"session_id": review["session"]["id"]})
    (proposal_id,) = history["jobs"][0]["problem_ids"]
    proposal = (await deliver(http, bridge, "collection_read", {"collection": "problems"}))["items"][0]
    assert proposal["id"] == proposal_id and proposal["source_report_id"] == report_id
    assert proposal["status"] == "proposed" and proposal["evidence_refs"] == ["OW-0001"]
    accepted = await deliver(
        http,
        bridge,
        "problem_update",
        {
            "problem_id": proposal_id,
            "revision": proposal["revision"],
            "status": "accepted",
        },
    )
    assert accepted["problem"]["status"] == "accepted"
    assert len(prompts) == 3
    assert report["content"] in prompts[-1]
    assert not await worker.run_once()
    snapshot = (await http.get("/api/snapshot")).json()
    assert not snapshot["repairs"]
    assert (await http.get("/api/studio")).json()["worker"]["queued"] == 0


async def test_report_retry_keeps_the_original_window_and_spends_once(studio_relay, monkeypatch):
    http, bridge, worker = studio_relay
    attempts = []

    async def invoke(self, prompt):
        attempts.append(json.loads(prompt.split("\nEVIDENCE DOCUMENT\n")[1]))
        if len(attempts) == 1:
            raise ValueError("Temporary failure")
        return "Current report"

    monkeypatch.setattr(Agent, "invoke", invoke)
    original = await deliver(
        http,
        bridge,
        "report_create",
        {
            "title": "Weekly status",
            "period": "week",
            "prompt": "Include recent gaps.",
            "scope": {"kind": "service", "id": "shop"},
        },
    )
    assert await worker.run_once()
    payload = {"job_id": original["job"]["id"]}
    first = await deliver(http, bridge, "job_retry", payload, duplicate=True)
    other_tab = await deliver(http, bridge, "job_retry", payload)
    assert first["job"]["id"] == other_tab["job"]["id"] != payload["job_id"]
    assert first["job"]["retry_of"] == payload["job_id"]
    assert first["report"]["id"] != original["report"]["id"]
    for key in ("title", "scope", "window_start", "window_end", "period", "session_id"):
        assert first["report"][key] == original["report"][key]
    assert await worker.run_once()
    assert not await worker.run_once()
    assert len(attempts) == 2
    assert attempts[0]["question"] == attempts[1]["question"] == "Include recent gaps."
    assert attempts[1]["context"]["generated_at"] > attempts[0]["context"]["generated_at"]
    original_record = await deliver(http, bridge, "report_read", {"report_id": original["report"]["id"]})
    assert original_record["report"]["status"] == "failed"
    final = await deliver(http, bridge, "job_retry", payload)
    assert final["job"]["status"] == "succeeded" and final["report"]["status"] == "succeeded"
    assert not await worker.run_once()


@pytest.mark.parametrize("action", ["incident_investigate", "improvement_create"])
async def test_explicit_retry_revalidates_scope_and_reuses_source_report(studio_relay, monkeypatch, action):
    http, bridge, worker = studio_relay
    calls = []

    async def invoke(self, prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return "Source report for this review."
        if len(calls) == 2:
            raise ValueError("First attempt failed")
        if action == "incident_investigate":
            return "Updated incident investigation."
        return json.dumps({"summary": "Current review", "problems": []})

    monkeypatch.setattr(Agent, "invoke", invoke)
    source = await deliver(http, bridge, "report_create", {})
    assert await worker.run_once()
    payload = (
        {"incident_ref": "OW-0001"}
        if action == "incident_investigate"
        else {
            "report_id": source["report"]["id"],
            "focus": "Assess current gaps",
        }
    )
    failed = await deliver(http, bridge, action, payload)
    assert await worker.run_once()
    result = await deliver(http, bridge, "job_retry", {"job_id": failed["job"]["id"]})
    assert result["session"]["id"] == failed["session"]["id"]
    assert await worker.run_once()
    assert len(calls) == 3
    if action == "improvement_create":
        assert "Source report for this review." in calls[-1] and "Assess current gaps" in calls[-1]
    else:
        assert "OW-0001" in calls[-1] and result["job"]["incident_ref"] == "OW-0001"


def test_retry_rejects_unfinished_cancelled_or_replaced_work(tmp_path):
    config = Config(data_dir=str(tmp_path))
    store = Store(config.data_dir)
    studio = Studio(config, store)

    def act(name, **payload):
        return studio.dispatch(name, payload, str(uuid4()))

    try:
        job = act("report_create")["job"]
        with pytest.raises(ValueError, match="failed or interrupted"):
            act("job_retry", job_id=job["id"])
        act("job_cancel", job_id=job["id"])
        with pytest.raises(ValueError, match="failed or interrupted"):
            act("job_retry", job_id=job["id"])
        failed = act("report_create")["job"]
        with store.db:
            studio._finish(failed, "interrupted", error="Stopped")
        act("message_send", session_id=failed["session_id"], content="Newer request")
        with pytest.raises(ValueError, match="newer"):
            act("job_retry", job_id=failed["id"])
    finally:
        store.close()


@pytest.mark.parametrize("host", ["bridge", "dashboard"])
async def test_embedded_worker_recovers_after_a_poll_failure(studio_relay, monkeypatch, caplog, host):
    from opswatch.dashboard import application as dashboard

    _, bridge, _ = studio_relay
    config, store = bridge.config, bridge.store
    studio = Studio(config, store)
    report = studio.dispatch("report_create", {}, str(uuid4()))["report"]
    saved = asyncio.Event()
    first_poll = True
    original = StudioWorker.run_once
    calls = 0

    async def fail_once(self):
        nonlocal first_poll
        if first_poll:
            first_poll = False
            raise sqlite3.OperationalError("simulated disk error with private details")
        completed = await original(self)
        if completed:
            saved.set()
        return completed

    async def invoke(self, prompt):
        nonlocal calls
        calls += 1
        return "Saved through supervision"

    monkeypatch.setattr(StudioWorker, "run_once", fail_once)
    monkeypatch.setattr(Agent, "invoke", invoke)
    if host == "dashboard":
        app = dashboard(config)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(saved.wait(), 8)
    else:
        for method in ("add_signal_handler", "remove_signal_handler"):
            monkeypatch.setattr(asyncio.get_running_loop(), method, lambda *args: None)
        task = asyncio.create_task(bridge.serve())
        try:
            await asyncio.wait_for(saved.wait(), 8)
            assert not task.done()
        finally:
            bridge.stop.set()
            await asyncio.wait_for(task, 2)
    assert calls == 1 and "private details" not in caplog.text
    read = studio.dispatch("report_read", {"report_id": report["id"]}, str(uuid4()))
    assert read["report"]["content"] == "Saved through supervision"


@pytest.mark.parametrize("outcome", ["success", "cancel", "budget", "stop"])
async def test_write_lock_during_reservation(studio_relay, monkeypatch, outcome):
    _, bridge, worker = studio_relay
    studio = Studio(bridge.config, bridge.store)
    worker.config.agent.max_per_hour = 1
    work = studio.dispatch("report_create", {}, str(uuid4()))
    started = asyncio.Event()
    reserve = worker._reserve
    calls = []
    attempts = 0

    def contend(current):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            studio.db.execute("BEGIN IMMEDIATE")
            started.set()
        return reserve(current)

    async def invoke(self, prompt):
        calls.append(prompt)
        return "Reserved once"

    monkeypatch.setattr(worker, "_reserve", contend)
    monkeypatch.setattr(Agent, "invoke", invoke)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.serve(stop) if outcome == "stop" else worker.run_once())
    try:
        await asyncio.wait_for(started.wait(), 3)
        if outcome == "stop":
            stop.set()
            await asyncio.wait_for(task, 1)
            assert not calls
            assert studio.db.execute("SELECT count(*) FROM agent_runs").fetchone()[0] == 0
            return
        await asyncio.sleep(0.4)
        assert not task.done() and attempts > 1 and not calls
        if outcome == "budget":
            studio.db.execute("INSERT INTO agent_runs(created,response) VALUES (?, 'other')", (time.time(),))
        studio.db.commit()
        if outcome == "cancel":
            studio.dispatch("job_cancel", {"job_id": work["job"]["id"]}, str(uuid4()))
        assert await asyncio.wait_for(task, 3)
    finally:
        studio.db.rollback()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    expected = {"cancel": "cancelled", "budget": "queued", "success": "succeeded"}[outcome]
    assert studio._get("jobs", work["job"]["id"], "Job")["status"] == expected
    assert studio._get("reports", work["report"]["id"], "Report")["status"] == expected
    assert not await worker.run_once()
    assert len(calls) == (1 if outcome == "success" else 0)
    receipts = [row[0] for row in studio.db.execute("SELECT response FROM agent_runs")]
    assert receipts == {"cancel": [], "budget": ["other"], "success": ["Reserved once"]}[outcome]
