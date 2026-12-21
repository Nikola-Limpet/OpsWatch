import asyncio
import sqlite3
import time

import httpx
import pytest

from opswatch.agent import Agent, DiagnosisResult
from opswatch.config import Config, Target
from opswatch.service import Service
from opswatch.storage import Store
from opswatch.telegram import Telegram
from opswatch.types import Observation


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    for key, value in {
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_CHAT_ID": "1",
        "TELEGRAM_USER_ID": "1",
    }.items():
        monkeypatch.setenv(key, value)
    cfg = Config.model_validate(
        {
            "data_dir": str(tmp_path),
            "failures_before_alert": 1,
            "recoveries_before_alert": 1,
            "telegram": {"enabled": True, "notifications": "important"},
            "targets": [Target(id="web", name="Web", kind="http", url="https://example.com").model_dump()],
        }
    )
    store = Store(cfg.data_dir)
    yield cfg, store
    store.close()


def observation(key="http", healthy=False, severity="warning", kind="performance", evidence=None):
    return Observation("web", key, kind, healthy, f"Problem {key}", evidence or {}, severity, True)


async def deliver(cfg, store, monkeypatch):
    sent = []
    async with httpx.AsyncClient() as client:
        bot = Telegram(cfg, store, client, Agent(cfg, store))

        async def send(message, markup=None):
            sent.append(message)

        monkeypatch.setattr(bot, "send", send)
        await bot.deliver()
    return sent


async def test_brief_warning_does_not_block_immediate_critical(monitor, monkeypatch):
    cfg, store = monitor
    store.observe(observation(), cfg)
    store.observe(observation("fatal", severity="critical", kind="availability"), cfg)
    sent = await deliver(cfg, store, monkeypatch)
    assert len(sent) == 1 and "CRITICAL" in sent[0]
    assert len(store.incidents()) == 2


async def test_cap_warning_remains_visible_without_telegram_or_agent_noise(monitor, monkeypatch):
    cfg, store = monitor
    now = time.time()
    cap = observation("runtime-logs", kind="monitoring", evidence={"records": 1000, "limit": 1000})
    store.observe(cap, cfg, now - 1000)
    store.observe(cap, cfg, now)
    assert len(store.incidents()) == 1
    assert await deliver(cfg, store, monkeypatch) == []
    cfg.agent.auto_diagnose = True
    async with httpx.AsyncClient() as client:
        service = Service(cfg, store, client)

        calls = []

        async def forbidden(*args, **kwargs):
            calls.append(args)
            return "Unnecessary diagnosis"

        monkeypatch.setattr(service.agent, "diagnose_result", forbidden)
        await service.auto_diagnose(store.incidents()[0])
        assert calls == []


async def test_persistent_warning_is_delivered_once_and_reminder_state_survives_restart(monitor, monkeypatch):
    cfg, store = monitor
    now = time.time()
    store.observe(observation(), cfg, now - 601)
    assert not store.pending()
    store.observe(observation(), cfg, now)
    assert len(await deliver(cfg, store, monkeypatch)) == 1
    other = Store(cfg.data_dir)
    try:
        other.observe(observation(), cfg)
        assert not other.pending()
        assert await deliver(cfg, other, monkeypatch) == []
    finally:
        other.close()


async def test_recovery_for_unsent_or_short_warning_is_silent(monitor, monkeypatch):
    cfg, store = monitor
    store.observe(observation(), cfg)
    store.observe(observation(healthy=True), cfg)
    assert await deliver(cfg, store, monkeypatch) == []
    assert store.incidents(status="resolved")


async def test_announced_long_outage_recovers_once_but_quiet_log_events_do_not(monitor, monkeypatch):
    cfg, store = monitor
    for key, kind in [("http", "availability"), ("log", "application error")]:
        store.observe(observation(key, severity="critical", kind=kind), cfg, time.time() - 700)
    assert len(await deliver(cfg, store, monkeypatch)) == 2
    for key, kind in [("http", "availability"), ("log", "application error")]:
        store.observe(observation(key, healthy=True, kind=kind), cfg)
    sent = await deliver(cfg, store, monkeypatch)
    assert len(sent) == 1 and "RECOVERED" in sent[0]


async def test_critical_escalation_bypasses_warning_reminder_cooldown(monitor, monkeypatch):
    cfg, store = monitor
    store.observe(observation(), cfg, time.time() - 700)
    store.observe(observation(), cfg)
    assert len(await deliver(cfg, store, monkeypatch)) == 1
    store.observe(observation(severity="critical"), cfg)
    sent = await deliver(cfg, store, monkeypatch)
    assert len(sent) == 1 and "CRITICAL" in sent[0]


async def test_old_queued_outage_is_dropped_after_resolution(monitor, monkeypatch):
    cfg, store = monitor
    store.observe(observation(severity="critical"), cfg, time.time() - 700)
    store.observe(observation(healthy=True), cfg)
    assert await deliver(cfg, store, monkeypatch) == []
    assert not store.pending()


@pytest.fixture
async def daemon(monitor, monkeypatch):
    cfg, store = monitor
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        service = Service(cfg, store, client)
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)

        async def tick(waiter, timeout):
            waiter.close()
            await asyncio.sleep(0)

        monkeypatch.setattr(asyncio, "wait_for", tick)
        yield service


async def test_telegram_outage_leaves_daemon_running_and_preserves_unsent_message(
    daemon, monkeypatch, caplog
):
    store = daemon.store
    store.observe(observation(severity="critical"), daemon.config)
    started, interrupted = asyncio.Event(), asyncio.Event()
    attempts, beats, flags = [], [], []
    save = store.set

    async def send(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()

    async def api(method, payload):
        if method == "getWebhookInfo":
            attempts.append(method)
            if len(attempts) < 3:
                raise RuntimeError("private webhook error")
        if method == "getUpdates":
            if not store.get("telegram_unavailable", False):
                await asyncio.Event().wait()
            return []
        return {}

    def record(key, value):
        if key == "telegram_unavailable":
            flags.append(value)
        if key == "heartbeat":
            beats.append(value)
            if len(beats) >= 3 and flags == [True, False]:
                daemon.stopped.set()
        save(key, value)

    monkeypatch.setattr(store, "set", record)
    monkeypatch.setattr(daemon.telegram, "api", api)
    monkeypatch.setattr(daemon.telegram, "send", send)
    async with asyncio.timeout(2):
        await daemon.run()
    assert len(beats) >= 3 and len(attempts) == 3
    assert flags == [True, False]
    assert started.is_set() and interrupted.is_set()
    assert len(store.pending()) == 1
    assert not store.get("telegram_last_delivery")
    assert "private webhook error" not in caplog.text


async def test_transport_failure_defers_batch_without_losing_other_messages(monitor):
    cfg, store = monitor
    cfg.telegram.notifications = "all"
    for key in ("first", "second"):
        store.observe(observation(key), cfg)
    calls = []

    def offline(request):
        calls.append(request.method)
        raise httpx.ConnectError("connection failed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as client:
        bot = Telegram(cfg, store, client, Agent(cfg, store))
        await bot.deliver()
        await bot.deliver()
    assert calls == ["POST"]
    assert store.get("telegram_retry_at") > time.time()
    assert [r[0] for r in store.db.execute("SELECT attempts FROM outbox ORDER BY id")] == [1, 0]
    assert not store.get("telegram_last_delivery")


@pytest.mark.parametrize("code", [sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_IOERR])
async def test_monitor_retries_only_busy_heartbeat(daemon, monkeypatch, code):
    daemon.telegram = None
    save = daemon.store.set
    beats = []

    def heartbeat(key, value):
        if key == "heartbeat":
            beats.append(value)
            if len(beats) == 1:
                error = sqlite3.OperationalError("database error")
                error.sqlite_errorcode = code
                raise error
            daemon.stopped.set()
        save(key, value)

    monkeypatch.setattr(daemon.store, "set", heartbeat)
    if code == sqlite3.SQLITE_IOERR:
        with pytest.raises(sqlite3.OperationalError):
            await daemon.run()
        assert not daemon.store.get("heartbeat")
    else:
        await daemon.run()
        assert len(beats) == 2
        assert daemon.store.get("heartbeat") == beats[-1]


@pytest.mark.parametrize("pending_warning", [True, False])
async def test_only_first_critical_escalation_requests_diagnosis(monitor, monkeypatch, pending_warning):
    cfg, store = monitor
    cfg.agent.auto_diagnose = True
    if pending_warning:
        cfg.telegram.warning_after_seconds = 0
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        service = Service(cfg, store, client)
        calls = []

        async def diagnose(prompt, context):
            item = context["incident"]
            calls.append((item["severity"], item["event"]))
            return DiagnosisResult("success", "Synthetic diagnosis")

        async def send(*args):
            pass

        monkeypatch.setattr(service.agent, "diagnose_result", diagnose)
        monkeypatch.setattr(service.telegram, "send", send)
        for severity in ("warning", "critical", "critical", "warning", "critical"):
            # Even when the per-target cooldown has elapsed, do not repeat.
            store.set("auto_diagnosed:web", 0)
            service._observe_items(cfg.targets[0], [observation(severity=severity)])
            await asyncio.gather(*service.background)
        assert calls == [("critical", "reminder")]
        assert len(store.pending()) == 1
        assert store.db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
