import asyncio
import gzip
import json
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
import yaml

from opswatch.config import load_config
from opswatch.repairs import Repairs
from opswatch.selection import projects, set_selection
from opswatch.storage import Store
from opswatch.types import Observation


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "data_dir": "data",
                "repair": {
                    "enabled": True,
                    "repositories": [
                        {"id": "shop", "github": "owner/shop", "checks": [["true"]]},
                    ],
                },
                "targets": [
                    {
                        "id": "web",
                        "name": "Shop",
                        "kind": "http",
                        "url": "https://example.com",
                        "repair_repo": "shop",
                    },
                    {
                        "id": "other",
                        "name": "Other",
                        "kind": "http",
                        "enabled": False,
                        "url": "https://other.example.com",
                    },
                ],
            }
        )
    )
    config = load_config(path)
    store = Store(config.data_dir)
    yield path, config, store
    store.close()


def command(kind="services", target="web", payload=None, **extra):
    return {
        "id": str(uuid4()),
        "kind": kind,
        "target": target,
        "payload": {"enabled": False} if payload is None else payload,
        "expires_at": 1060.0,
        **extra,
    }


def test_studio_commands_are_bounded_actions_not_arbitrary_worker_instructions(workspace):
    _, config, store = workspace
    worker = bridge(config, store, None)
    valid = command("studio", "workspace", {"action": "session_create", "payload": {"title": "API"}})
    assert worker.valid_command(valid)
    assert not worker.valid_command(command("studio", "workspace", {"action": "shell", "payload": {}}))
    assert not worker.valid_command(command("studio", "other", valid["payload"]))


async def test_automatic_scan_and_job_are_visible_after_bridge_sync(workspace, monkeypatch):
    from test_cloud_store import MemoryRelay

    from opswatch.auto_reviews import scan
    from opswatch.cloud_relay import application
    from opswatch.reviews import PullRequests

    _, config, store = workspace
    requests = PullRequests(config, store)
    requests.configure_automatic("on")

    async def ready(repo, since):
        return [(since + 1, 17, 1)]

    monkeypatch.setattr("opswatch.auto_reviews.open_pulls", ready)
    await scan(requests)
    app = application(MemoryRelay(), "bridge-secret-test", "csrf-secret")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert await bridge(config, store, client).sync_once()
        data = (await client.get("/api/snapshot")).json()
        assert data["auto_reviews"]["enabled"] is True
        assert data["auto_reviews"]["last_scan"]["queued"] == 1
        assert data["pr_reviews"][0]["automatic"] is True


async def test_review_request_round_trip_validates_and_publishes_the_local_job_once(workspace):
    from test_cloud_store import MemoryRelay

    from opswatch.cloud_relay import application

    path, config, store = workspace
    relay = MemoryRelay()
    app = application(relay, "bridge-secret-test", "csrf-secret")
    identity = str(uuid4())
    headers = {
        "Origin": "http://localhost",
        "X-OpsWatch-CSRF": "csrf-secret",
        "X-OpsWatch-Request-ID": identity,
    }
    payload = {"repository": "shop", "number": 17}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        worker = bridge(config, store, client)
        assert await worker.sync_once()
        assert (await client.post("/api/reviews", json=payload)).status_code == 403
        for change, code in [
            ({"repository": "web"}, 404),  # A service ID is not an eligible repository.
            ({"number": True}, 400),
            ({"number": 0}, 400),
            ({"url": "https://other.example"}, 400),
        ]:
            response = await client.post("/api/reviews", headers=headers, json={**payload, **change})
            assert response.status_code == code
        assert not relay.data.commands
        for _ in range(2):
            response = await client.post("/api/reviews", headers=headers, json=payload)
            assert response.status_code == 202
            assert response.json()["command_id"] == identity
        assert len(relay.data.commands) == 1
        queued = relay.data.commands[0]
        assert queued["kind"] == "review"
        assert queued["target"] == "shop"
        assert queued["payload"] == {"number": 17}
        conflict = await client.post("/api/reviews", headers=headers, json={**payload, "number": 18})
        assert conflict.status_code == 409
        assert await worker.sync_once()
        receipt = (await client.get(f"/api/commands/{identity}")).json()
        assert receipt["state"] == "done"
        assert receipt["result"]["status"] == "queued"
        assert "reviews" not in receipt["result"]
        data = (await client.get("/api/snapshot")).json()
        assert len(data["pr_reviews"]) == 1
        assert data["pr_reviews"][0]["id"] == receipt["result"]["id"]
        assert data["pr_reviews"][0]["pr_url"] == "https://github.com/owner/shop/pull/17"
        assert str(path.parent) not in str(data["pr_reviews"])
        # A repository removed locally since synchronization cannot be used by an older snapshot.
        next_id = str(uuid4())
        headers["X-OpsWatch-Request-ID"] = next_id
        assert (
            await client.post("/api/reviews", headers=headers, json={**payload, "number": 18})
        ).status_code == 202
        set_selection(config, "services", "web", False)
        assert await worker.sync_once()
        rejected = (await client.get(f"/api/commands/{next_id}")).json()
        assert rejected["state"] == "error"
        assert rejected["result"] is None
        assert rejected["error"] == "Choose a repository mapped to an enabled service"


def test_bridge_checks_review_payload_independently(workspace):
    _, config, store = workspace
    worker = bridge(config, store, None)
    for body in [{"number": 1, "publish": True}, {"number": False}, {"number": 1_000_000_000}, {}]:
        assert not worker.valid_command(command("review", "shop", body))
    assert not worker.valid_command(command("review", "../shop", {"number": 1}))


def test_bridge_accepts_small_clock_lag_without_extending_expired_leases(workspace):
    _, config, store = workspace
    worker = bridge(config, store, None)
    assert worker.valid_command(command(expires_at=1122))
    assert not worker.valid_command(command(expires_at=1000))
    assert not worker.valid_command(command(expires_at=1151))


def test_old_evidence_and_command_text_cannot_block_sync(workspace, monkeypatch):
    from opswatch import cloud_bridge
    from opswatch.cloud_relay import validate_sync
    from opswatch.redact import redact_text

    _, config, store = workspace
    worker = bridge(config, store, None)
    bad = {"label\x00": "A\x00B\ud800C 🎒"}
    good = {"label�": "A�B�C 🎒"}
    assert redact_text(bad["label\x00"]) == good["label�"]
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda _: {"queries": [bad]})
    result = {"id": str(uuid4()), "result": bad, "error": None}
    # Include a legacy receipt persisted before cleaning was introduced.
    with store.db:
        store.db.execute(
            "INSERT INTO cloud_bridge_commands(id,result) VALUES (?,?)",
            (result["id"], json.dumps(result)),
        )
    worker.save_result({**result, "id": str(uuid4())})
    sync = {"snapshot": cloud_bridge.relay_snapshot(config), "results": worker.pending_results()}
    validate_sync(sync)
    assert sync["snapshot"]["queries"] == [good]
    assert [item["result"] for item in sync["results"]] == [good, good]


async def test_upgrade_and_rollback_preserve_project_checks_with_an_older_relay(workspace):
    _, config, store = workspace
    store.observe(Observation("web", "http", "availability", True, "Up"), config)
    sent = []

    def exchange(request):
        sent.append(body(request))
        # Upgrade the dashboard on request two, roll back on request three.
        headers = {"X-OpsWatch-Project-Checks": "from-services"} if len(sent) == 2 else {}
        return httpx.Response(200, json={"acknowledged": [], "command": None}, headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        worker = bridge(config, store, client)
        for _ in range(3):
            worker.next_snapshot = 0
            assert await worker.sync_once()
        assert await worker.sync_once()
    for i, payload in enumerate(sent):
        snapshot = payload["snapshot"]
        web = next(s for p in snapshot["projects"] for s in p["services"] if s["id"] == "web")
        if i == 2:
            assert web["checks_from_service"] and not web["checks"]
        else:
            assert web["checks"] and web["checks"] == snapshot["services"][0]["checks"]


def test_mirrored_project_checks_only_travel_once_and_remain_readable(workspace):
    from opswatch.cloud_bridge import relay_snapshot
    from opswatch.cloud_relay import public_snapshot, validate_sync

    _, config, store = workspace
    store.observe(Observation("web", "http", "availability", True, "Up", {"status": 200}), config)
    wire = relay_snapshot(config)
    validate_sync({"snapshot": wire})
    entry = next(s for p in wire["projects"] for s in p["services"] if s["id"] == "web")
    assert not entry["checks"] and entry["checks_from_service"]
    data = public_snapshot(wire, 1000, 1001)
    project = next(s for p in data["projects"] for s in p["services"] if s["id"] == "web")
    assert project["checks"] and project["checks"] == data["services"][0]["checks"]
    assert "checks_from_service" not in project
    assert not entry["checks"]


def test_large_event_history_keeps_current_checks_and_marks_partial_history(monkeypatch):
    from opswatch import cloud_bridge
    from opswatch.cloud_relay import public_snapshot, validate_sync

    history = [
        {
            "kind": "query performance",
            "key": str(i),
            "checked": i,
            "stale": True,
            "evidence": {"query": "q" * 500},
        }
        for i in range(40)
    ]
    checks = [
        {"kind": "monitoring", "key": "collector", "stale": True, "healthy": None},
        {"kind": "application error", "key": "active", "stale": False, "healthy": 0},
        *history,
    ]
    original = {
        "services": [{"id": "db", "checks": checks, "status": "warning"}],
        "projects": [{"id": "app", "services": [{"id": "db", "checks": checks}]}],
        "queries": history[::-1],
    }
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda config: original)
    monkeypatch.setattr(cloud_bridge, "REQUEST_LIMIT", 14000)
    result = cloud_bridge.relay_snapshot(None)
    assert result and result["history_limited"]
    assert len(cloud_bridge.encoded(result)) <= 7000
    validate_sync({"snapshot": result})
    public = public_snapshot(result, 100, 100)
    seen = public["services"][0]["checks"]
    assert seen == public["projects"][0]["services"][0]["checks"]
    assert seen[:2] == checks[:2] and seen[-1] == history[-1]
    assert public["queries"][0] == history[-1]
    assert len(original["services"][0]["checks"]) == 42


@pytest.mark.parametrize("invalid", ["targets: [broken", "timezone: Invalid/Clock"])
async def test_incomplete_config_edit_keeps_read_only_status_and_refuses_mutations(workspace, invalid):
    from opswatch.studio import studio_snapshot

    path, config, store = workspace
    sent = []
    original = path.read_text()
    path.write_text(invalid)

    def exchange(request):
        sent.append(body(request))
        return httpx.Response(
            200, json={"acknowledged": [], "command": command() if len(sent) == 1 else None}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        worker = bridge(config, store, client)
        assert await worker.sync_once()
        assert sent[0]["snapshot"]["studio"]["worker"]["settings_invalid"]
        assert sent[0]["snapshot"]["summary"]["total"] == 1
        assert sent[1]["results"][0]["error"]
        assert path.read_text() == invalid
        path.write_text(original + "\nagent: {max_per_hour: 17}\n")
        assert await worker.sync_once()
    assert not sent[2]["snapshot"]["studio"]["worker"].get("settings_invalid")
    assert studio_snapshot(config)["worker"]["budget"]["limit"] == 17


async def test_last_mutation_in_a_full_batch_schedules_a_fresh_snapshot(workspace):
    path, config, store = workspace
    items = [
        command("studio", "workspace", {"action": "collection_read", "payload": {"collection": "reports"}})
        for _ in range(7)
    ] + [command()]
    sent = []

    def exchange(request):
        payload = body(request)
        sent.append(payload)
        return httpx.Response(
            200,
            json={
                "acknowledged": [entry["id"] for entry in payload.get("results", [])],
                "command": items.pop(0) if items else None,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        worker = bridge(config, store, client)
        worker.next_snapshot = 1030
        assert await worker.sync_once()
        assert not load_config(path).targets[0].enabled
        assert await worker.sync_once()
    assert all("snapshot" not in payload for payload in sent[:8])
    assert sent[8]["snapshot"]["summary"]["total"] == 0


def test_pending_result_batch_leaves_room_for_the_next_snapshot(workspace):
    from opswatch.cloud_bridge import REQUEST_LIMIT, encoded

    _, config, store = workspace
    worker = bridge(config, store, None)
    for _ in range(50):
        worker.save_result({"id": str(uuid4()), "result": {"content": "x" * 59000}, "error": None})
    results = worker.pending_results()
    assert 0 < len(results) < 50
    assert len(encoded({"snapshot": "a" * (REQUEST_LIMIT // 2), "results": results})) < REQUEST_LIMIT
    with store.db:
        store.db.executemany(
            "UPDATE cloud_bridge_commands SET acknowledged=1 WHERE id=?", [(item["id"],) for item in results]
        )
    assert len(results) + len(worker.pending_results()) == 50


async def test_history_read_sends_only_the_receipt(workspace, monkeypatch):
    from opswatch import cloud_bridge

    _, config, store = workspace
    read = command("studio", "workspace", {"action": "collection_read", "payload": {"collection": "reports"}})
    sent = []

    def exchange(request):
        sent.append(body(request))
        return httpx.Response(200, json={"acknowledged": [], "command": read if len(sent) == 1 else None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        worker = bridge(config, store, client)
        worker.next_snapshot = 1030
        monkeypatch.setattr(cloud_bridge, "relay_snapshot", lambda _: pytest.fail("Unnecessary snapshot"))
        assert await worker.sync_once()
    assert sent[0] == {}
    assert list(sent[1]) == ["results"]
    assert sent[1]["results"][0]["error"] is None


def test_only_allowlisted_action_errors_reach_the_browser(workspace, monkeypatch):
    from opswatch.studio import Studio

    _, config, store = workspace
    worker = bridge(config, store, None)

    def refuse(*args):
        raise ValueError(detail)

    monkeypatch.setattr(Studio, "dispatch", refuse)
    conflict = "The problem revision changed. Reload before saving."
    for detail in (conflict, conflict + " Private path /private/config.yaml"):
        action = command("studio", "workspace", {"action": "session_create", "payload": {}})
        assert worker.process_command(action) == (True, False)
        error = worker.pending_results()[-1]["error"]
        assert (error == conflict) == (detail == conflict)
        assert "private" not in error.lower()


async def test_sync_log_is_useful_without_private_urls_or_bodies(workspace, caplog):
    _, config, store = workspace

    def reject(request):
        return httpx.Response(400, text="private response")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
        assert not await bridge(config, store, client).sync_once()
    assert "HTTPStatusError" in caplog.text and "400" in caplog.text
    assert all(word not in caplog.text for word in ["private response", "localhost", "bridge-secret-test"])


def test_studio_bridge_commands_persist_sessions_once_and_publish_them(workspace):
    from opswatch.studio import studio_snapshot

    _, config, store = workspace
    worker = bridge(config, store, None)
    action = command(
        "studio", "workspace", {"action": "session_create", "payload": {"title": "Investigate Shop"}}
    )
    assert worker.process_command(action) == (True, True)
    first = worker.pending_results()[0]
    assert first["error"] is None
    session_id = first["result"]["session"]["id"]
    assert worker.process_command(action) == (True, False)
    overview = studio_snapshot(config)
    assert overview["counts"]["sessions"] == 1
    assert overview["sessions"][0]["id"] == session_id


def test_old_read_receipts_do_not_fill_outbox_and_mutation_replay_stays_safe(workspace):
    from opswatch.cloud_store import READ_RESULT_RETENTION
    from opswatch.studio import Studio

    _, config, store = workspace
    studio = Studio(config, store)
    session = studio.dispatch("session_create", {}, str(uuid4()))["session"]["id"]
    worker = bridge(config, store, None)
    read = command("studio", "workspace", {"action": "session_read", "payload": {"session_id": session}})
    mutation = command()
    assert worker.process_command(read)[0]
    assert worker.process_command(mutation)[0]
    assert len(worker.pending_results()) == 2
    worker.clock = lambda: 1061 + READ_RESULT_RETENTION
    assert [item["id"] for item in worker.pending_results()] == [mutation["id"]]
    assert worker.process_command(mutation) == (True, False)
    assert (
        store.db.execute("SELECT count(*) FROM cloud_bridge_commands WHERE id=?", (read["id"],)).fetchone()[0]
        == 0
    )


def test_read_receipt_expiry_migrates_existing_bridge_storage_without_losing_results(workspace):
    _, config, store = workspace
    store.db.execute(
        "CREATE TABLE cloud_bridge_commands(id TEXT PRIMARY KEY,result TEXT NOT NULL,"
        "acknowledged INTEGER NOT NULL DEFAULT 0)"
    )
    identity = str(uuid4())
    store.db.execute(
        "INSERT INTO cloud_bridge_commands VALUES(?,?,0)",
        (identity, json.dumps({"id": identity, "result": {"enabled": False}, "error": None})),
    )
    store.db.commit()
    worker = bridge(config, store, None)
    assert worker.pending_results()[0]["id"] == identity
    assert "discard_after" in {row[1] for row in store.db.execute("PRAGMA table_info(cloud_bridge_commands)")}


def test_snapshot_compaction_preserves_open_incidents_and_active_repairs(monkeypatch):
    from opswatch import cloud_bridge

    snapshot = {
        "incidents": [{"ref": f"OW-{n:04d}", "status": "resolved", "title": "x" * 180} for n in range(30)]
        + [{"ref": "OW-9999", "status": "open", "title": "Old open error"}],
        "repairs": [{"id": f"RF-{n:04d}", "status": "cancelled", "summary": "x" * 180} for n in range(30)]
        + [{"id": "RF-9999", "status": "coding", "summary": "Active"}],
        "pr_reviews": [{"id": f"PR-{n:04d}", "status": "passed", "summary": "x" * 180} for n in range(30)]
        + [
            {"id": "PR-9999", "status": "reviewing"},
            {"id": "PR-9998", "status": "queued"},
            {"id": "PR-9997", "status": "partial", "comment_status": "pending"},
        ],
        "queries": [],
    }
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda config: snapshot)
    monkeypatch.setattr(cloud_bridge, "REQUEST_LIMIT", 4000)
    result = cloud_bridge.relay_snapshot(None)
    assert result is not None
    assert any(i["ref"] == "OW-9999" for i in result["incidents"])
    assert any(j["id"] == "RF-9999" for j in result["repairs"])
    assert {"PR-9999", "PR-9998", "PR-9997"} <= {job["id"] for job in result["pr_reviews"]}
    assert len(snapshot["incidents"]) == 31


def test_compaction_retains_pending_comments_and_total_failure_count(monkeypatch):
    from opswatch import cloud_bridge

    pending = {"id": "PR-9900", "status": "passed", "comment_status": "pending"}
    failed = {"status": "passed", "comment_status": "failed", "summary": "x" * 180}
    snapshot = {
        "pr_reviews": [dict(failed, id=f"PR-{n:04d}") for n in range(80)] + [pending],
        "review_failed_deliveries": 80,
    }
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda config: snapshot)
    monkeypatch.setattr(cloud_bridge, "REQUEST_LIMIT", 4000)
    result = cloud_bridge.relay_snapshot(None)
    assert result["review_failed_deliveries"] == 80
    assert pending in result["pr_reviews"]
    assert len(result["pr_reviews"]) < 80
    assert len(snapshot["pr_reviews"]) == 81


class UnreadableBody(httpx.AsyncByteStream):
    def __aiter__(self):
        raise AssertionError("The bridge must never read anonymous response bodies")


@pytest.mark.parametrize(
    "second,error",
    [
        (401, None),
        (403, None),
        (302, "relay_login_redirect"),
        (200, "relay_access"),
        (None, "relay_unverified"),
    ],
)
@pytest.mark.parametrize("gateway", ["vercel", "generic"])
async def test_sso_requires_fresh_confirmed_denial_on_both_paths(workspace, second, error, caplog, gateway):
    from opswatch.cloud_bridge import CloudBridge

    _, config, store = workspace
    visits, posts = [], []

    def probe(request):
        assert request.url.host == "relay.invalid"
        assert not request.url.query
        assert {"authorization", "cookie", "x-vercel-protection-bypass"}.isdisjoint(request.headers)
        accept = request.headers["Accept"]
        visits.append((request.url.path, accept))
        status = 302 if accept == "*/*" else (401 if request.url.path == "/" else second)
        if status is None:
            raise httpx.ReadTimeout("private-marker")
        location = "https://id.invalid/signin?state=private-marker"
        if gateway == "vercel":
            location = "https://vercel.com/sso-api?" + urlencode(
                {"url": str(request.url), "nonce": "private-marker"}
            )
        headers = (
            {"location": location, "set-cookie": "_vercel_sso_nonce=private-marker"} if status == 302 else {}
        )
        return httpx.Response(status, headers=headers, stream=UnreadableBody())

    def send(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"acknowledged": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        worker = CloudBridge(
            config,
            store,
            client=client,
            anonymous_transport=httpx.MockTransport(probe),
            url="https://relay.invalid",
            token="private-marker",
            bypass_token="private-marker",
            publish_icons=False,
        )
        assert await worker.sync_once() is (error is None)
    assert sorted(visits) == sorted(
        (p, a) for p in ["/", "/api/snapshot"] for a in ["*/*", "application/json"]
    )
    assert len(posts) == int(error is None)
    assert (store.get("cloud_bridge_last_error") or {}).get("code") == error
    assert bool(store.get("cloud_bridge_exposure")) is (second == 200)
    assert "private-marker" not in caplog.text


@pytest.mark.parametrize(
    ("status", "location", "expected"),
    [
        (200, "", "relay_access"),
        (204, "", "relay_access"),
        (302, "/sso/login?state=private-marker", "relay_login_redirect"),
        (307, "https://other.invalid/private-marker", "relay_unverified"),
        (404, "", "relay_unverified"),
        (500, "", "relay_unverified"),
        (None, "", "relay_unverified"),
    ],
)
async def test_anonymous_checks_never_send_credentials_or_sync_unverified_views(
    workspace, caplog, monkeypatch, status, location, expected
):
    from opswatch.cloud_bridge import CloudBridge

    _, config, store = workspace
    visits, posts = [], []

    def probe(request):
        visits.append(request.url.path)
        assert request.method == "GET"
        assert request.url.host == "relay.invalid"
        assert not request.url.query
        assert not request.content
        assert {"authorization", "cookie", "x-vercel-protection-bypass"}.isdisjoint(request.headers)
        if request.url.path == "/":
            return httpx.Response(401, headers={"set-cookie": "auth=private-marker"}, stream=UnreadableBody())
        if status is None:
            raise httpx.ConnectTimeout("private-marker", request=request)
        return httpx.Response(status, headers={"location": location}, stream=UnreadableBody())

    def send(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"acknowledged": []})

    monkeypatch.setenv("HTTPS_PROXY", "http://private-marker.invalid")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(send),
        cookies={"private": "private-marker"},
        auth=("bridge", "private-marker"),
    ) as client:
        worker = CloudBridge(
            config,
            store,
            client=client,
            anonymous_transport=httpx.MockTransport(probe),
            clock=lambda: 1000,
            url="https://relay.invalid",
            token="private-marker",
            bypass_token="private-marker",
        )
        assert not await worker.sync_once()
        assert worker.icon_task is None
    assert sorted(visits) == ["/", "/api/snapshot"]
    assert not posts
    assert store.get("cloud_bridge_last_error") == {"at": 1000, "code": expected}
    assert not store.db.execute("SELECT 1 FROM cloud_bridge_commands").fetchone()
    assert "private-marker" not in caplog.text


async def test_anonymous_timeout_does_not_hide_public_route(workspace, monkeypatch):
    from opswatch import cloud_bridge

    _, config, store = workspace
    monkeypatch.setattr(cloud_bridge, "ACCESS_TIMEOUT", 0.05)

    async def probe(request):
        if request.url.path == "/":
            await asyncio.Event().wait()
        return httpx.Response(200, stream=UnreadableBody())

    worker = bridge(config, store, None)
    worker.anonymous_transport = httpx.MockTransport(probe)
    assert not await worker.sync_once()
    assert store.get("cloud_bridge_last_error")["code"] == "relay_access"
    assert store.get("cloud_bridge_exposure") is True


@pytest.mark.parametrize("cancel", [False, True])
async def test_sso_followup_obeys_deadline_and_worker_cancellation(workspace, monkeypatch, cancel):
    from opswatch import cloud_bridge

    _, config, store = workspace
    pending = asyncio.Event()
    closed = asyncio.Event()

    async def probe(request):
        if request.headers["accept"] == "*/*":
            location = "https://vercel.com/sso-api?" + urlencode({"url": str(request.url), "nonce": "test"})
            return httpx.Response(302, headers={"location": location}, stream=UnreadableBody())
        pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(cloud_bridge, "ACCESS_TIMEOUT", 6 if cancel else 0.1)
    worker = cloud_bridge.CloudBridge(
        config,
        store,
        url="https://relay.invalid",
        token="local-test",
        anonymous_transport=httpx.MockTransport(probe),
    )
    async with asyncio.timeout(3):
        task = asyncio.create_task(worker._anonymous_check("/api/snapshot"))
        await pending.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == "relay_unverified"
    assert closed.is_set()
    assert worker.access_checked is None


async def test_access_expiry_during_snapshot_construction_blocks_the_upload(workspace, monkeypatch):
    from unittest.mock import AsyncMock

    _, config, store = workspace
    now = 1000
    worker = bridge(config, store, None)
    worker.clock = lambda: now
    worker.anonymous_transport = httpx.MockTransport(lambda _: httpx.Response(403 if now == 1000 else 200))

    def build_snapshot(*args, **kwargs):
        nonlocal now
        now += 61
        return {"value": "private-fixture"}

    monkeypatch.setattr("opswatch.cloud_bridge.relay_snapshot", build_snapshot)
    exchange = AsyncMock()
    monkeypatch.setattr(worker, "exchange", exchange)
    assert not await worker.sync_once()
    exchange.assert_not_awaited()
    assert store.get("cloud_bridge_last_error") == {"at": 1061, "code": "relay_access"}
    assert store.get("cloud_bridge_exposure") is True


async def test_access_must_still_be_protected_when_command_arrives(workspace):
    path, config, store = workspace
    now = 1000

    def slow_relay(request):
        nonlocal now
        now += 61
        return httpx.Response(200, json={"acknowledged": [], "command": command(expires_at=1100)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_relay)) as client:
        worker = bridge(config, store, client)
        worker.clock = lambda: now
        worker.anonymous_transport = httpx.MockTransport(
            lambda _: httpx.Response(403 if now == 1000 else 200)
        )
        assert not await worker.sync_once()
    assert store.get("cloud_bridge_last_error")["code"] == "relay_access"
    assert not store.db.execute("SELECT 1 FROM cloud_bridge_commands").fetchone()
    assert load_config(path).targets[0].enabled


async def test_relay_access_expiry_restart_recovery_and_exposure_window(workspace):
    from opswatch.cloud_bridge import CloudBridge

    _, config, store = workspace
    now, anonymous = 1000, 403
    visits, posts = [], []
    old = {
        "id": str(uuid4()),
        "kind": "services",
        "target": "web",
        "payload": {"enabled": False},
        "expires_at": 1179,
    }

    def probe(request):
        visits.append(request.url.path)
        return httpx.Response(anonymous if request.url.path == "/" else 401, stream=UnreadableBody())

    def send(request):
        assert request.headers["authorization"] == "Bearer bridge-secret-test"
        assert request.headers["x-vercel-protection-bypass"] == "private-marker"
        posts.append(body(request))
        return httpx.Response(200, json={"acknowledged": [], "command": old if len(posts) == 3 else None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:

        def start():
            return CloudBridge(
                config,
                store,
                client=client,
                anonymous_transport=httpx.MockTransport(probe),
                clock=lambda: now,
                url="https://relay.invalid",
                token="bridge-secret-test",
                bypass_token="private-marker",
                publish_icons=False,
            )

        worker = start()
        assert await worker.sync_once()
        now = 1059
        assert await worker.sync_once()
        assert len(posts) == 2
        assert len(visits) == 2
        now, anonymous = 1060, 200
        assert not await worker.sync_once()
        assert store.get("cloud_bridge_last_error")["code"] == "relay_access"
        assert len(posts) == 2
        assert len(visits) == 4
        now, anonymous = 1061, 403
        resumed = start()
        assert await resumed.sync_once()
        assert len(visits) == 6
        assert "snapshot" in posts[2]
        assert posts[3]["results"][0]["error"] == "Invalid or expired command."
        assert store.get("cloud_bridge_last_error") is None
        assert not start().valid_command(old)
        now += 31
        assert resumed.valid_command({**old, "id": str(uuid4()), "expires_at": now + 120})
        assert next(target for target in config.targets if target.id == "web").enabled
        now = 990
        assert await resumed.sync_once()
        assert len(visits) == 8  # Clock rollback invalidates cached denial.


def bridge(config, store, client):
    from opswatch.cloud_bridge import CloudBridge

    return CloudBridge(
        config,
        store,
        client=client,
        clock=lambda: 1000.0,
        url="http://localhost",
        token="bridge-secret-test",
        anonymous_transport=httpx.MockTransport(lambda _: httpx.Response(403)),
        publish_icons=False,
    )


def body(request):
    assert request.url.path == "/api/bridge/sync"
    assert request.headers["authorization"] == "Bearer bridge-secret-test"
    assert request.headers["content-encoding"] == "gzip"
    return json.loads(gzip.decompress(request.content))


async def test_selection_executes_locally_and_acknowledges_immediately(workspace):
    path, config, store = workspace
    item = command()
    sent = []

    def relay(request):
        sent.append(body(request))
        if len(sent) == 1:
            return httpx.Response(200, json={"acknowledged": [], "command": item})
        return httpx.Response(200, json={"acknowledged": [item["id"]], "command": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        assert await bridge(config, store, client).sync_once()
    assert load_config(path).targets[0].enabled is False
    assert sent[1]["results"] == [
        {"id": item["id"], "result": {"enabled": False, "targets": ["web"]}, "error": None}
    ]
    assert "snapshot" in sent[0]
    assert not sent[1]["snapshot"]["services"]


async def test_response_loss_restart_and_duplicate_delivery_never_reexecutes(workspace):
    path, config, store = workspace
    item = command()
    sent = []

    def disconnected(request):
        sent.append(body(request))
        if len(sent) == 1:
            return httpx.Response(200, json={"acknowledged": [], "command": item})
        raise httpx.ReadError("remote-body-secret", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(disconnected)) as client:
        assert not await bridge(config, store, client).sync_once()
    set_selection(config, "services", "web", True)
    retried = []

    def recovered(request):
        retried.append(body(request))
        return httpx.Response(
            200, json={"acknowledged": [item["id"]], "command": item if len(retried) == 1 else None}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(recovered)) as client:
        resumed = bridge(load_config(path), store, client)
        assert await resumed.sync_once()
        assert await resumed.sync_once()
    assert load_config(path).targets[0].enabled is True
    assert retried[0]["results"][0]["id"] == item["id"]
    assert not retried[-1].get("results")


@pytest.mark.parametrize(
    "changes",
    [
        {"expires_at": 999},
        {"expires_at": True},
        {"expires_at": float("inf")},
        {"expires_at": 10**400},
        {"expires_at": 1201},
        {"kind": "shell"},
        {"payload": {"enabled": "false"}},
        {"payload": {"enabled": False, "command": "echo bad"}},
        {"target": "missing"},
        {"extra": "not allowed"},
    ],
)
async def test_invalid_commands_return_bounded_error_without_mutating(workspace, changes):
    path, config, store = workspace
    before = path.read_bytes()
    item = command(**changes)
    sent = []

    def relay(request):
        sent.append(body(request))
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "acknowledged": [r["id"] for r in sent[-1].get("results", [])],
                    "command": item if len(sent) == 1 else None,
                }
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        assert await bridge(config, store, client).sync_once()
    assert path.read_bytes() == before
    assert sent[1]["results"][0]["result"] is None
    assert 0 < len(sent[1]["results"][0]["error"]) <= 500


async def test_invalid_uuid_is_ignored(workspace):
    path, config, store = workspace
    before = path.read_bytes()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"acknowledged": [], "command": command(id="../../config.yaml")}
            )
        )
    ) as client:
        assert await bridge(config, store, client).sync_once()
    assert path.read_bytes() == before


async def test_fix_uses_current_mapping_and_returns_only_public_job(workspace):
    path, config, store = workspace
    incident = store.observe(
        Observation(
            "web",
            "error",
            "application error",
            False,
            "Broken",
            {"token": "private-test-token"},
            immediate=True,
        ),
        config,
    )
    item = command("fix", incident["ref"], {})
    sent = []

    def relay(request):
        sent.append(body(request))
        return httpx.Response(200, json={"acknowledged": [], "command": item if len(sent) == 1 else None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        assert await bridge(config, store, client).sync_once()
    jobs = Repairs(config, store).list()
    assert len(jobs) == 1 and jobs[0]["requested_by"] == "cloud-dashboard"
    result = sent[1]["results"][0]["result"]
    assert result["status"] == "queued"
    assert "evidence" not in result and "repository" not in result
    assert "private-test-token" not in json.dumps(sent)


async def test_fix_reloads_configuration_and_rejects_removed_mapping(workspace):
    path, config, store = workspace
    incident = store.observe(
        Observation("web", "error", "application error", False, "Broken", immediate=True), config
    )
    raw = yaml.safe_load(path.read_text())
    raw["targets"][0].pop("repair_repo")
    path.write_text(yaml.safe_dump(raw))
    item = command("fix", incident["ref"], {})
    sent = []

    def relay(request):
        sent.append(body(request))
        return httpx.Response(200, json={"acknowledged": [], "command": item if len(sent) == 1 else None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        assert await bridge(config, store, client).sync_once()
    assert Repairs(config, store).list() == []
    assert "repair repository is mapped" in sent[1]["results"][0]["error"]


def test_cloud_repair_refusals_are_actionable_and_do_not_echo_private_details(workspace, monkeypatch):
    path, config, store = workspace
    worker = bridge(config, store, None)
    raw = yaml.safe_load(path.read_text())
    raw["repair"]["max_per_day"] = 1
    path.write_text(yaml.safe_dump(raw))

    def submit(key, kind="application error"):
        entry = store.observe(Observation("web", key, kind, False, "Problem", immediate=True), config)
        request = command("fix", entry["ref"], {})
        worker.process_command(request)
        return next(r["error"] for r in worker.pending_results() if r["id"] == request["id"])

    assert submit("first") is None
    assert "daily repair limit" in submit("second").lower()
    assert "configuration review" in submit("third", "security")

    def unknown(*args, **kwargs):
        raise ValueError("Repairs are not enabled /private/local/data")

    monkeypatch.setattr(Repairs, "enqueue", unknown)
    assert submit("fourth") == "Command could not be completed locally. Review local configuration and state."
    assert len(Repairs(config, store).list()) == 1


async def test_project_command_resolves_current_local_group(workspace):
    path, config, store = workspace
    identity = next(p["id"] for p in projects(config) if p["name"] == "Shop")
    item = command("projects", identity)
    count = 0

    def relay(request):
        nonlocal count
        body(request)
        count += 1
        return httpx.Response(200, json={"acknowledged": [], "command": item if count == 1 else None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        assert await bridge(config, store, client).sync_once()
    assert load_config(path).targets[0].enabled is False


async def test_snapshot_interval_does_not_send_credentials_or_local_paths(workspace, monkeypatch):
    path, config, store = workspace
    monkeypatch.setenv("TEST_API_TOKEN", "private-credential-test")
    store.observe(
        Observation(
            "web", "error", "application error", False, "private-credential-test failed", immediate=True
        ),
        config,
    )
    sent = []

    def relay(request):
        sent.append(body(request))
        return httpx.Response(200, json={"acknowledged": [], "command": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        worker = bridge(config, store, client)
        assert await worker.sync_once()
        assert await worker.sync_once()
        worker.clock = lambda: 1031
        assert await worker.sync_once()
    assert ["snapshot" in payload for payload in sent] == [True, False, True]
    serialized = json.dumps(sent)
    assert "private-credential-test" not in serialized
    assert str(path.parent) not in serialized


@pytest.mark.parametrize(
    "url",
    [
        "http://relay.example.com",
        "https://user:password@example.com",
        "https://relay.example.com/?token=secret",
        "file:///tmp/relay",
    ],
)
def test_relay_url_rejects_insecure_or_credential_urls(workspace, url):
    from opswatch.cloud_bridge import CloudBridge

    _, config, store = workspace
    with pytest.raises(ValueError):
        CloudBridge(config, store, url=url, token="secret", publish_icons=False)


async def test_cli_installs_separate_private_bridge_unit_without_secrets(workspace, tmp_path, monkeypatch):
    from opswatch.cli import execute, parser

    path, config, store = workspace
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("OPSWATCH_RELAY_BRIDGE_TOKEN", "never-in-unit")
    args = parser().parse_args(["--config", str(path), "install-cloud-service"])
    await execute(args, config, store)
    unit = tmp_path / ".config/systemd/user/opswatch-cloud-bridge.service"
    assert unit.stat().st_mode & 0o777 == 0o600
    text = unit.read_text()
    assert " cloud-bridge\n" in text and "Restart=on-failure" in text
    assert "never-in-unit" not in text and "EnvironmentFile=" not in text
    import shutil
    import subprocess

    if shutil.which("systemd-analyze"):
        checked = subprocess.run(
            ["systemd-analyze", "--user", "verify", str(unit)], capture_output=True, text=True
        )
        assert checked.returncode == 0, checked.stderr
    assert not (unit.parent / "opswatch.service").exists()
    with pytest.raises(ValueError):
        await execute(args, config, store)


async def test_icons_do_not_block_commands_and_publish_only_enabled_targets(workspace, monkeypatch):
    from opswatch.favicons import Favicons, Icon

    path, config, store = workspace
    config.targets[1].repair_repo = "shop"
    release = asyncio.Event()
    calls = []
    sent = []

    async def icon(self, target):
        calls.append(target)
        await release.wait()
        return Icon(b"\x89PNG\r\n\x1a\ncontent", "image/png")

    monkeypatch.setattr(Favicons, "get", icon)

    def relay(request):
        sent.append(body(request))
        return httpx.Response(200, json={"acknowledged": [], "command": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        worker = bridge(config, store, client)
        worker.publish_icons = True
        assert "https://other.example.com" not in worker.favicons.origins["web"]
        assert await asyncio.wait_for(worker.sync_once(), timeout=1)
        await asyncio.sleep(0)
        release.set()
        await worker.icon_task
        assert await worker.sync_once()
        assert await worker.sync_once()
    assert calls == ["web"]
    assert sent[1]["icons"][0]["target"] == "web"
    assert "icons" not in sent[2]


async def test_unexpected_remote_response_is_silent_and_does_not_mutate(workspace, caplog):
    path, config, store = workspace
    before = path.read_bytes()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text="private-remote-body-secret"))
    ) as client:
        assert not await bridge(config, store, client).sync_once()
    assert path.read_bytes() == before
    assert "private-remote-body-secret" not in caplog.text
    assert "bridge-secret-test" not in caplog.text


async def test_bridge_uses_single_process_lock_and_stops_gracefully(workspace):
    _, config, store = workspace
    entered = asyncio.Event()

    async def relay(request):
        body(request)
        entered.set()
        return httpx.Response(200, json={"acknowledged": [], "command": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        first, second = bridge(config, store, client), bridge(config, store, client)
        task = asyncio.create_task(first.serve())
        await entered.wait()
        try:
            with pytest.raises(ValueError, match="already running"):
                await second.serve()
        finally:
            first.stop.set()
            await asyncio.wait_for(task, timeout=1)
        second.stop.set()
        await asyncio.wait_for(second.serve(), timeout=1)


async def test_crash_after_local_mutation_never_replays_on_restart(workspace, monkeypatch):
    from opswatch import cloud_bridge

    path, config, store = workspace
    item = command()
    before = set_selection

    class ProcessCrash(BaseException):
        pass

    def interrupted(*args):
        before(*args)
        raise ProcessCrash

    monkeypatch.setattr(cloud_bridge, "set_selection", interrupted)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"acknowledged": [], "command": item})
        )
    ) as client:
        with pytest.raises(ProcessCrash):
            await bridge(config, store, client).sync_once()
    monkeypatch.setattr(cloud_bridge, "set_selection", before)
    before(config, "services", "web", True)
    sent = []

    def relay(request):
        sent.append(body(request))
        return httpx.Response(
            200, json={"acknowledged": [item["id"]], "command": item if len(sent) == 1 else None}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        assert await bridge(load_config(path), store, client).sync_once()
    assert load_config(path).targets[0].enabled is True
    assert sent[0]["results"][0]["error"] and sent[0]["results"][0]["result"] is None


async def test_large_snapshot_and_icons_are_budgeted_without_stalling(workspace, monkeypatch):
    from opswatch import cloud_bridge

    _, config, store = workspace
    original = cloud_bridge.snapshot(config)
    original["incidents"] = [{"ref": f"OW-{n}", "evidence": {"detail": "x" * 30000}} for n in range(200)]
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda _: original)
    sizes = []

    def relay(request):
        payload = body(request)
        sizes.append(len(gzip.decompress(request.content)))
        assert sizes[-1] <= 4 * 1024 * 1024
        assert payload["snapshot"]["projects"] == original["projects"] if "snapshot" in payload else True
        return httpx.Response(200, json={"acknowledged": [], "command": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        worker = bridge(config, store, client)
        worker.icons = {"web": {"target": "web", "content_type": "image/png", "data_base64": "a" * 349528}}
        assert await worker.sync_once()
        assert await worker.sync_once()
    assert len(sizes) == 2
    assert worker.next_snapshot > 1000


async def test_multiple_large_icons_use_remaining_request_budget(workspace, monkeypatch):
    from opswatch import cloud_bridge

    _, config, store = workspace
    config.targets = [config.targets[0].model_copy(update={"id": f"web-{n}"}) for n in range(8)]
    config._source_path = None
    monkeypatch.setattr(cloud_bridge, "snapshot", lambda _: {"incidents": [{"detail": "x" * 1500000}]})
    counts = []

    def relay(request):
        payload = body(request)
        assert len(gzip.decompress(request.content)) <= 4 * 1024 * 1024
        counts.append(len(payload.get("icons", [])))
        return httpx.Response(200, json={"acknowledged": [], "command": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as client:
        worker = bridge(config, store, client)
        worker.icons = {
            t.id: {"target": t.id, "content_type": "image/png", "data_base64": "a" * 349528}
            for t in config.targets
        }
        assert await worker.sync_once()
        assert await worker.sync_once()
    assert sum(counts) == 8
    assert counts[0] < 8
    assert not worker.icons


def test_cloud_incident_action_queues_one_local_agent_and_publishes_progress(workspace):
    from opswatch.dashboard import snapshot

    _, config, store = workspace
    item = store.observe(
        Observation("web", "probe", "security", False, "Repeated probes", {"requests": 12}, immediate=True),
        config,
    )
    worker = bridge(config, store, None)
    request = command(
        "studio", "workspace", {"action": "incident_investigate", "payload": {"incident_ref": item["ref"]}}
    )
    assert worker.process_command(request) == (True, True)
    result = worker.pending_results()[0]
    assert result["error"] is None
    assert result["result"]["job"]["status"] == "queued"
    assert worker.process_command(request) == (True, False)
    assert store.db.execute("SELECT count(*) FROM studio_jobs").fetchone()[0] == 1
    assert snapshot(config)["investigations"][0]["id"] == result["result"]["job"]["id"]


async def test_repository_scan_relay_has_no_path_or_command_input_and_returns_summary_only(workspace):
    from test_cloud_store import MemoryRelay

    from opswatch.cloud_relay import application

    _, config, store = workspace
    relay = MemoryRelay()
    identity = str(uuid4())
    headers = {
        "Origin": "http://localhost",
        "X-OpsWatch-CSRF": "csrf-secret",
        "X-OpsWatch-Request-ID": identity,
    }
    payload = {"repository": "shop"}
    app = application(relay, "bridge-secret-test", "csrf-secret")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        worker = bridge(config, store, client)
        assert await worker.sync_once()
        assert (await client.post("/api/scans", json=payload)).status_code == 403
        assert not worker.valid_command(command("scan", "shop", {"url": "https://example.org"}))
        for change, code in [
            ({"repository": "web"}, 404),
            ({"repository": "../demo"}, 400),
            ({"path": "."}, 400),
        ]:
            response = await client.post("/api/scans", headers=headers, json={**payload, **change})
            assert response.status_code == code
        for _ in range(2):
            response = await client.post("/api/scans", headers=headers, json=payload)
            assert response.status_code == 202
            assert response.json()["command_id"] == identity
        assert len(relay.data.commands) == 1 and relay.data.commands[0]["payload"] == {}
        assert await worker.sync_once()
        receipt = (await client.get(f"/api/commands/{identity}")).json()
        assert receipt["state"] == "done" and receipt["result"]["summary_only"]
        view = (await client.get("/api/snapshot")).json()
        assert view["repository_scans"] == [receipt["result"]] and not view["pr_reviews"]


async def test_sync_persists_sanitized_error_and_clears_it_on_recovery(workspace, monkeypatch):
    from unittest.mock import AsyncMock

    _, config, store = workspace
    worker = bridge(config, store, None)
    request = httpx.Request("POST", "https://example.invalid/private")
    failed = httpx.HTTPStatusError("private-marker", request=request, response=httpx.Response(503))
    monkeypatch.setattr(worker, "exchange", AsyncMock(side_effect=[failed, {"acknowledged": []}]))
    assert not await worker.sync_once()
    assert store.get("cloud_bridge_heartbeat") == 1000
    assert store.get("cloud_bridge_last_error") == {"at": 1000, "code": "http_503"}
    assert await worker.sync_once()
    assert store.get("cloud_bridge_last_error") is None


async def test_an_oversized_snapshot_does_not_look_like_healthy_sync(workspace, monkeypatch):
    from unittest.mock import AsyncMock

    _, config, store = workspace
    worker = bridge(config, store, None)
    monkeypatch.setattr("opswatch.cloud_bridge.relay_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "exchange", AsyncMock(return_value={"acknowledged": []}))
    assert await worker.sync_once()  # Still poll for commands.
    assert store.get("cloud_bridge_last_error") == {"at": 1000, "code": "snapshot_too_large"}
