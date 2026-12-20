import asyncio
import sqlite3
import time

import httpx
import pytest

from opswatch.config import Blocker, Config, Policy, Target
from opswatch.security import Security, scan_path
from opswatch.service import Service
from opswatch.storage import Store
from opswatch.types import AccessEvent


@pytest.fixture
def target():
    return Target(
        id="web",
        name="Web",
        kind="http",
        url="https://example.com",
        blocker=Blocker(kind="webhook", url="https://firewall.example.com/block"),
    )


def event(i, trusted=True, ip="8.8.4.4"):
    paths = ["/.env", "/.git/config", "/wp-login.php"]
    return AccessEvent("web", str(i), time.time(), ip, paths[i % 3], 404, trusted)


@pytest.mark.parametrize("path", ["/.env", "/.git/config", "/%2e%2e/%2e%2e/etc/passwd", "/actuator/env"])
def test_known_probe_paths(path):
    assert scan_path(path)


@pytest.mark.parametrize("path", ["/api/users", "/login", "/assets/theme.css", "/docs/git/tutorial"])
def test_regular_paths_are_not_probes(path):
    assert scan_path(path) is None


@pytest.mark.parametrize("restart", [False, True])
async def test_failed_alert_write_does_not_lose_a_seen_scan_or_repeat_a_block(
    tmp_path, target, monkeypatch, restart
):
    cfg = Config(
        data_dir=str(tmp_path),
        targets=[target],
        policy=Policy(auto_block=True, dry_run=False, scan_min_requests=3, scan_min_paths=3),
    )
    store = Store(cfg.data_dir)
    events = [event(i) for i in range(3)]
    blocks = []

    async def collect(_target):
        # The provider may advance its cursor or repeat an overlapping page.
        return [], list(events)

    async def block(_target, ip):
        blocks.append(ip)
        return "Synthetic action recorded"

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected IO"))) as c:
        service = Service(cfg, store, c)
        service.daemon = True
        monkeypatch.setattr(service.collector, "collect", collect)
        monkeypatch.setattr(service.security, "block", block)
        finish = store._finish_sample

        def locked(item, *args):
            if item.kind == "security":
                error = sqlite3.OperationalError("database is busy")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return finish(item, *args)

        monkeypatch.setattr(store, "_finish_sample", locked)
        await service.cycle()
        assert blocks == ["8.8.4.4"]
        assert not store.incidents() and not store.pending()
        monkeypatch.setattr(store, "_finish_sample", finish)
        if restart:
            store.close()
            store = Store(cfg.data_dir)
            service = Service(cfg, store, c)
            service.daemon = True
            monkeypatch.setattr(service.collector, "collect", collect)
            monkeypatch.setattr(service.security, "block", block)
            events.clear()
        await service.cycle()
        await service.cycle(all_targets=True)
        incidents = store.incidents()
        assert len(incidents) == 1
        assert incidents[0]["kind"] == "security" and incidents[0]["occurrences"] == 1
        assert incidents[0]["evidence"]["requests"] == 3
        assert incidents[0]["action"] == "Synthetic action recorded"
        assert len(store.pending()) == 1
        assert blocks == ["8.8.4.4"]
    store.close()


async def test_other_reader_waits_for_the_action_receipt(tmp_path, target, monkeypatch):
    cfg = Config(
        data_dir=str(tmp_path),
        targets=[target],
        policy=Policy(auto_block=True, dry_run=False, scan_min_requests=3, scan_min_paths=3),
    )
    store, second = Store(cfg.data_dir), Store(cfg.data_dir)
    started, finish = asyncio.Event(), asyncio.Event()

    async def handle(_target, _ip):
        started.set()
        await finish.wait()
        return "Synthetic result"

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected IO"))
        ) as c:
            detector, reader = Security(cfg, store, c), Security(cfg, second, c)
            monkeypatch.setattr(detector, "block", handle)
            for i in range(2):
                await detector.inspect(target, event(i))
            task = asyncio.create_task(detector.inspect(target, event(2)))
            try:
                await asyncio.wait_for(started.wait(), 2)
                assert not list(reader.pending_alerts(target))
            finally:
                finish.set()
                original = await task
            (recovered,) = reader.pending_alerts(target)
            assert recovered.action == "Synthetic result"
            assert "action_receipt" not in recovered.evidence
            assert second.observe(recovered, cfg)
            assert store.observe(original, cfg) is None
            assert store.incidents()[0]["action"] == "Synthetic result"
    finally:
        second.close()
        store.close()


@pytest.mark.parametrize("case", ["polled", "ingested", "stale", "damaged"])
async def test_recovery_preserves_diagnosis_rules_and_never_stops_collection(
    tmp_path, target, monkeypatch, case
):
    cfg = Config(
        data_dir=str(tmp_path),
        targets=[target],
        policy=Policy(scan_min_requests=3, scan_min_paths=3),
    )
    cfg.agent.auto_diagnose = True
    store = Store(cfg.data_dir)
    diagnoses, collections = [], []

    async def diagnose(incident):
        diagnoses.append(incident["ref"])

    async def collect(t):
        collections.append(t.id)
        return [], []

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected IO"))
        ) as c:
            service = Service(cfg, store, c)
            service.daemon = True
            service.telegram = object()
            monkeypatch.setattr(service, "auto_diagnose", diagnose)
            monkeypatch.setattr(service.collector, "collect", collect)
            for i in range(3):
                e = event(i)
                e.pushed = case == "ingested"
                await service.security.inspect(target, e)
            with store.db:
                if case == "damaged":
                    store.db.execute("UPDATE pending_security_alerts SET evidence='{'")
                if case == "stale":
                    store.db.execute(
                        "UPDATE pending_security_alerts SET evidence=json_set(evidence,'$.last_request',1)"
                    )
            await service.cycle()
            await asyncio.gather(*service.background)
            await service.cycle(all_targets=True)
            assert collections == ["web", "web"]
            assert diagnoses == (["OW-0001"] if case == "polled" else [])
            assert len(store.incidents()) == 1
            assert not list(service.security.pending_alerts(target))
            if case == "damaged":
                assert "damaged" in store.incidents()[0]["evidence"]["notice"]
    finally:
        store.close()


async def test_only_one_writer_consumes_a_deferred_ingest_alert(tmp_path, target):
    cfg = Config(
        data_dir=str(tmp_path),
        targets=[target],
        policy=Policy(scan_min_requests=3, scan_min_paths=3),
    )
    store, second = Store(cfg.data_dir), Store(cfg.data_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected IO"))
        ) as c:
            detector = Security(cfg, store, c)
            for i in range(3):
                pushed = event(i)
                pushed.pushed = True
                original = await detector.inspect(target, pushed)
            (recovered,) = Security(cfg, second, c).pending_alerts(target)
            assert recovered.evidence["source"] == "ingest"
            assert store.observe(original, cfg)
            assert second.observe(recovered, cfg) is None
            assert not list(detector.pending_alerts(target))
            assert len(store.pending()) == 1
            assert store.incidents()[0]["occurrences"] == 1
    finally:
        second.close()
        store.close()


async def test_repeated_scan_blocks_only_once_and_records_evidence(tmp_path, target, monkeypatch):
    monkeypatch.setenv("OPSWATCH_BLOCK_TOKEN", "secret-test-token")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "blocked", "ttl_enforced": True})

    cfg = Config(
        data_dir=str(tmp_path),
        policy=Policy(auto_block=True, dry_run=False, scan_min_requests=6, scan_min_paths=3),
    )
    store = Store(str(tmp_path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        security = Security(cfg, store, client)
        for i in range(5):
            assert await security.inspect(target, event(i)) is None
        alert = await security.inspect(target, event(5))
        assert "Blocked" in alert.action
        assert alert.evidence["requests"] == 6
        assert await security.inspect(target, event(5)) is None  # Overlapping poll.
        await security.inspect(target, event(6))
        assert len(requests) == 1
    store.close()


async def test_untrusted_requests_cannot_seed_a_trusted_block(tmp_path, target):
    cfg = Config(
        data_dir=str(tmp_path),
        policy=Policy(auto_block=True, dry_run=False, scan_min_requests=6, scan_min_paths=3),
    )
    store = Store(str(tmp_path))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("must not block"))
    ) as client:
        security = Security(cfg, store, client)
        for i in range(8):
            await security.inspect(target, event(i, trusted=False))
        assert await security.inspect(target, event(9)) is None
    store.close()


async def test_dry_run_allowlist_and_old_events(tmp_path, target):
    cfg = Config(
        data_dir=str(tmp_path),
        policy=Policy(
            auto_block=True, dry_run=True, scan_min_requests=3, scan_min_paths=3, allow_cidrs=["1.1.1.0/24"]
        ),
    )
    store = Store(str(tmp_path))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("dry run made request"))
    ) as client:
        security = Security(cfg, store, client)
        assert not security.permitted("1.1.1.1")
        assert not security.permitted("10.0.0.1")
        assert not security.permitted("203.0.113.42")
        old = event(9)
        old.timestamp -= 900
        assert await security.inspect(target, old) is None
        for i in range(2):
            assert await security.inspect(target, event(i)) is None
        alert = await security.inspect(target, event(2))
        assert "Dry run" in alert.action
        assert store.db.execute("SELECT count(*) FROM blocks").fetchone()[0] == 0
    store.close()


async def test_firewall_failure_does_not_claim_success(tmp_path, target, monkeypatch):
    monkeypatch.setenv("OPSWATCH_BLOCK_TOKEN", "test-secret-value")
    cfg = Config(
        data_dir=str(tmp_path),
        policy=Policy(auto_block=True, dry_run=False, scan_min_requests=3, scan_min_paths=3),
    )
    store = Store(str(tmp_path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))) as client:
        security = Security(cfg, store, client)
        for i in range(2):
            await security.inspect(target, event(i))
        alert = await security.inspect(target, event(2))
        assert alert.action.startswith("Blocking failed")
        assert store.db.execute("SELECT count(*) FROM blocks").fetchone()[0] == 0
    store.close()


async def test_unattributed_probes_alert_without_blocking(tmp_path, target):
    cfg = Config(
        data_dir=str(tmp_path),
        policy=Policy(auto_block=True, dry_run=False, scan_min_requests=3, scan_min_paths=3),
    )
    store = Store(str(tmp_path))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("no IP to block"))
    ) as client:
        security = Security(cfg, store, client)
        for i in range(2):
            await security.inspect(target, event(i, trusted=False, ip=""))
        result = await security.inspect(target, event(2, trusted=False, ip=""))
        assert result.severity == "warning"
        assert "did not include a client IP" in result.action
    store.close()
