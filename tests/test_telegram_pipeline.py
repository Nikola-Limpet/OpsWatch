"""Owner actions, diagnosis outcomes and repair delivery under failure."""

import asyncio
import time
from contextlib import closing
from unittest.mock import AsyncMock, call

import httpx
import pytest

from opswatch.config import Config
from opswatch.health import health_report
from opswatch.repairs import RepairWorker
from opswatch.service import Service
from opswatch.storage import Store
from opswatch.telegram import TelegramError
from opswatch.types import Observation


@pytest.fixture
async def monitor(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-bot")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_USER_ID", "1,3")
    config = Config(
        data_dir=str(tmp_path),
        telegram={"enabled": True, "interactive_controls": True},
        repair={
            "enabled": True,
            "max_per_day": 100,
            "repositories": [{"id": "web", "github": "owner/web", "checks": [["test"]]}],
        },
        targets=[dict(id="web", name="Web", kind="http", url="https://example.org", repair_repo="web")],
    )
    with closing(Store(config.data_dir)) as store:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request"))
        ) as client:
            service = Service(config, store, client)
            service.telegram.api = AsyncMock(return_value={})
            service.telegram.send = AsyncMock()
            yield service


def seed(service, number=1):
    return service.store.observe(
        Observation("web", f"failure-{number}", "application error", False, "Exception", immediate=True),
        service.config,
    )


def button(n, data, *, user=1, chat=42, date=100):
    return {
        "update_id": n,
        "callback_query": {
            "id": f"click-{n}",
            "from": {"id": user},
            "data": data,
            "message": {"from": {"id": 1}, "chat": {"id": chat}, "date": date},
        },
    }


async def test_standalone_poll_checks_actual_clicker_and_chat_acknowledges_and_deduplicates(monitor):
    bot = monitor.telegram
    bot.command = AsyncMock()
    stopped = asyncio.Event()
    answers = []

    async def api(method, payload):
        if method == "getUpdates":
            assert payload["allowed_updates"] == ["message", "callback_query"]
            stopped.set()
            data = "ow:diagnose:OW-0001"
            return [
                button(1, data, user=2),
                button(2, data, chat=99),
                button(3, "ow:model:OW-0001"),
                button(4, "ow:diagnose:OW-0001 /fix OW-0001"),
                button(5, data, date=0),
                button(6, data, user=3),
                button(6, data, user=3),
                button(7, "ow:repair:RF-0001"),
            ]
        if method == "answerCallbackQuery":
            answers.append(payload["show_alert"])
        return {}

    bot.api = api
    await bot.poll(stopped)
    assert answers == [True] * 5 + [False] * 2
    assert monitor.store.get("telegram_offset") == 8
    await bot._update(button(6, "ow:diagnose:OW-0001", user=3))
    assert bot.command.await_args_list == [call("/diagnose OW-0001", "3"), call("/repair RF-0001", "1")]


async def test_buttons_use_real_queue_and_refuse_to_start_a_resolved_incident(monitor):
    bot = monitor.telegram
    jobs = RepairWorker(monitor.config, monitor.store).jobs
    ref = seed(monitor)["ref"]
    await bot._update(button(1, f"ow:fix:{ref}"))
    job = jobs.list()[0]
    assert job["requested_by"] == "1" and job["status"] == "queued"
    await bot._update(button(2, f"ow:cancelfix:{job['id']}"))
    assert jobs.get(job["id"])["status"] == "cancelled"
    with monitor.store.db:
        monitor.store.db.execute("UPDATE incidents SET status='resolved'")
    await bot._update(button(3, f"ow:fix:{ref}"))
    assert bot.api.await_args.args[1]["show_alert"]
    assert len(jobs.list()) == 1


async def test_disabled_buttons_are_neither_shown_nor_accepted_in_either_mode(monitor):
    bot = monitor.telegram
    ref = seed(monitor)["ref"]
    RepairWorker(monitor.config, monitor.store).jobs.enqueue(ref, "1")
    monitor.config.telegram.interactive_controls = False
    for mode in ("standalone", "hermes"):
        monitor.config.telegram.mode = mode
        for command in ("/incidents", "/repairs", "/incident " + ref, "/repair RF-0001"):
            await bot.command(command, "1")
            assert "callback_data" not in str(bot.send.await_args)
        assert not await bot.callback(f"ow:diagnose:{ref}", "1", "42", "x", mode=mode)
        assert bot.api.await_args.args[1]["show_alert"]


async def test_expired_query_does_not_dispatch(monitor):
    bot = monitor.telegram
    bot.api.side_effect = TelegramError("expired", 400)
    bot.command = AsyncMock()
    await bot._update(button(1, "ow:diagnose:OW-0001"))
    bot.command.assert_not_awaited()


@pytest.mark.parametrize("reason", ["busy", "quota", "provider", "blank", "delivery", "resolved"])
async def test_auto_diagnosis_only_publishes_and_cools_down_after_a_useful_result(monitor, reason):
    item = seed(monitor)
    agent, bot, store = monitor.agent, monitor.telegram, monitor.store
    if reason == "busy":
        await agent.lock.acquire()
    elif reason == "quota":
        monitor.config.agent.max_per_hour = 1
        with store.db:
            store.db.execute("INSERT INTO agent_runs(created,response) VALUES (?,?)", (time.time(), "prior"))
    elif reason == "delivery":
        bot.send.side_effect = TelegramError("unavailable")

    async def invoke(prompt):
        if reason == "provider":
            raise RuntimeError("Provider unavailable")
        if reason == "resolved":
            with store.db:
                store.db.execute("UPDATE incidents SET status='resolved'")
        return " \n " if reason == "blank" else "Verify the deployment"

    agent.invoke = AsyncMock(side_effect=invoke)
    await monitor.auto_diagnose(item)
    assert bot.send.await_count == int(reason == "delivery")
    assert store.get("auto_diagnosed:web") is None
    if reason in {"busy", "quota"}:
        agent.invoke.assert_not_called()
    if reason in {"provider", "blank"}:
        assert not store.get("conversation:owner")
        assert store.db.execute("SELECT count(*) FROM agent_runs").fetchone()[0] == 1
    if reason == "busy":
        agent.lock.release()
        await monitor.auto_diagnose(item)
        assert "Verify the deployment" in bot.send.await_args.args[0]
        assert store.get("auto_diagnosed:web")


@pytest.mark.parametrize(
    ("key", "status", "early"), [("log:x", 503, True), ("sentry:1", None, True), ("log:x", 404, False)]
)
async def test_important_mode_can_alert_on_repeated_errors_while_keeping_reminder_limit(
    monitor, key, status, early
):
    settings = monitor.config.telegram
    settings.notifications = "important"
    item = Observation(
        "web", key, "application error", False, "error", {"status": status, "count": 100}, immediate=True
    )
    monitor.store.observe(item, monitor.config)
    assert not monitor.store.pending()
    settings.important_error_threshold = 2
    monitor.store.observe(item, monitor.config)
    await monitor.telegram.deliver()
    monitor.store.observe(item, monitor.config)
    await monitor.telegram.deliver()
    assert monitor.telegram.send.await_count == int(early)


async def test_failed_first_repair_does_not_block_others_and_backoff_survives_restart(monitor, caplog):
    config, store, bot = monitor.config, monitor.store, monitor.telegram
    worker = RepairWorker(config, store)
    first, second = [worker.jobs.enqueue(seed(monitor, n)["ref"], "1")["id"] for n in range(2)]
    bot.send.side_effect = [RuntimeError("private-transport-error"), None]
    await worker.notify_pending(bot)
    assert first in bot.send.await_args_list[0].args[0] and second in bot.send.await_args_list[1].args[0]
    assert worker.jobs.get(second)["notified"] and not worker.jobs.get(first)["notified"]
    assert "private-transport-error" not in caplog.text
    with closing(Store(config.data_dir)) as restarted:
        replacement = RepairWorker(config, restarted)
        await replacement.notify_pending(bot)
        assert bot.send.await_count == 2
        assert {"check": "telegram", "status": "delayed", "count": 1} in health_report(config)["problems"]
        with restarted.db:
            restarted.db.execute("UPDATE repair_notification_retries SET retry_at=0")
        bot.send.side_effect = None
        await replacement.notify_pending(bot)
        assert bot.send.await_count == 3 and first in bot.send.await_args.args[0]
        assert not restarted.db.execute("SELECT 1 FROM repair_notification_retries").fetchone()


@pytest.mark.parametrize("failed", [True, False])
async def test_late_receipt_never_delays_or_acknowledges_a_newer_result(monitor, failed):
    worker = RepairWorker(monitor.config, monitor.store)
    ref = worker.jobs.enqueue(seed(monitor)["ref"], "1")["id"]

    async def change(*args):
        worker.jobs.update(ref, "blocked", error="New failure")
        if failed:
            raise RuntimeError("retry")

    monitor.telegram.send.side_effect = change
    await worker.notify_pending(monitor.telegram)
    assert [j["id"] for j in worker.jobs.pending_notifications()] == [ref]
    monitor.telegram.send.side_effect = None
    await worker.notify_pending(monitor.telegram)
    assert "New failure" in monitor.telegram.send.await_args.args[0]
    assert not worker.jobs.pending_notifications()


async def test_explicit_rate_limit_survives_restart_and_expired_status_is_skipped(monitor):
    worker = RepairWorker(monitor.config, monitor.store)
    jobs, bot = worker.jobs, monitor.telegram
    ref = jobs.enqueue(seed(monitor)["ref"], "1")["id"]
    bot.send.side_effect = TelegramError("retry later", 429, 100)
    await worker.notify_pending(bot)
    jobs.update(ref, "blocked", error="latest")
    with closing(Store(monitor.config.data_dir)) as restarted:
        worker = RepairWorker(monitor.config, restarted)
        await worker.notify_pending(bot)
        assert bot.send.await_count == 1
        restarted.set("telegram_retry_at", 0)
        bot.send.side_effect = None
        await worker.notify_pending(bot)
        assert "latest" in bot.send.await_args.args[0]
        assert not restarted.db.execute("SELECT 1 FROM repair_notification_retries").fetchone()
