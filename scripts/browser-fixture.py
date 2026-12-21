"""Emit synthetic API responses and production HTML/CSP without listening on a socket."""

import json
import tempfile
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from opswatch.cloud_relay import ASSETS
from opswatch.config import Config
from opswatch.dashboard import snapshot
from opswatch.outcomes import outcomes
from opswatch.repairs import Repairs
from opswatch.repository_scans import RepositoryScans
from opswatch.review_feedback import save_assessment
from opswatch.review_metrics import ReviewMetrics
from opswatch.reviews import PullRequests
from opswatch.storage import Store
from opswatch.studio import Studio, studio_snapshot
from opswatch.types import Observation
from opswatch.verification_delay import defer_verification
from opswatch.web_assets import FONT_NAMES, frontend_page


def monitoring(config, store, now):
    store.set("heartbeat", now)
    store.set("repair_heartbeat", now)
    for offset, latency in enumerate((52, 190, 93, 125)):
        store.observe(
            Observation(
                "cart",
                "query:1",
                "query performance",
                True,
                "Inventory latency",
                {
                    "query": "SELECT quantity FROM inventory WHERE sku = $1",
                    "interval_calls": 25,
                    "interval_total_ms": 25 * latency,
                    "interval_mean_ms": latency,
                    "threshold_ms": 200,
                },
            ),
            config,
            now - 900 * (3 - offset),
        )
    issue = store.observe(
        Observation(
            "cart",
            "http",
            "availability",
            False,
            "Cart returned 503",
            {"http_status": 503, "latency_ms": 290},
            "critical",
            immediate=True,
        ),
        config,
        now,
    )
    repairs = Repairs(config, store)
    job = repairs.enqueue(issue["ref"], "fixture")
    repairs.update(
        job["id"],
        "pr_open",
        pr_url="https://github.com/owner/cart/pull/4",
        commit_sha="a" * 40,
        base_sha="b" * 40,
    )


def conversations(config, store, now):
    studio = Studio(config, store)
    store.set("studio_heartbeat", now)

    def dispatch(action, **payload):
        return studio.dispatch(action, payload, str(uuid4()))

    # Store genuine read responses without starting a worker or invoking an agent.
    scope = {"kind": "service", "id": "cart"}
    report = dispatch("report_create", scope=scope, period="day", title="Cart operations")
    with store.db:
        studio._finish(report["job"], "succeeded", content="The cart check returned **503**.")
    session = dispatch("session_create", title="Cart investigation", scope=scope)["session"]
    queued = dispatch("message_send", session_id=session["id"], content="What changed in the cart?")
    with store.db:
        studio._finish(queued["job"], "succeeded", content="Inspect the **cart deployment** before retrying.")
    return {
        "studio": studio_snapshot(config),
        "sessions": {
            identity: dispatch("session_read", session_id=identity, limit=20)
            for identity in (session["id"], report["session"]["id"])
        },
        "report": dispatch("report_read", report_id=report["report"]["id"]),
    }


def security(requests, now):
    RepositoryScans(requests).enqueue("cart")
    report = {
        "files": 32,
        "packages": 17,
        "manifests": 1,
        "checked_manifests": 1,
        "inventory": [{"path": "app/uv.lock", "packages": 17}],
        "finding_count": 1,
        "by_severity": {"high": 1},
        "by_kind": {"dependency": 1},
        "database_updated": now - 3600,
        "findings": [
            {
                "kind": "dependency",
                "severity": "high",
                "rule": "ADVISORY-FIXTURE",
                "path": "app/uv.lock",
                "package": "inventory-demo",
                "installed": "1.1",
                "fixed": "1.2",
            }
        ],
    }
    with requests.db as db:
        db.execute(
            "UPDATE repository_scans SET status='complete',head_sha=?,report=?",
            ("a" * 40, json.dumps(report)),
        )


def populated_fixture(directory):
    config = Config(
        data_dir=str(Path(directory) / "review"),
        repair={
            "enabled": True,
            "repositories": [{"id": "cart", "github": "owner/cart", "checks": [["true"]]}],
        },
        targets=[
            {
                "id": "cart",
                "kind": "http",
                "name": "Cart",
                "url": "https://cart.invalid",
                "repair_repo": "cart",
            }
        ],
    )

    def state():
        return {**snapshot(config, include_feedback=True, include_nightly=True), "local_outcomes": True}

    with closing(Store(config.data_dir)) as store:
        now = time.time()
        monitoring(config, store, now)
        defer_verification(store.directory, one_shot=True)
        requests = PullRequests(config, store)
        requests.enqueue("cart", 4)
        security(requests, now)
        store.set("review_heartbeat", now)
        store.set("scan_advisories", {"status": "missing", "updated_at": None})
        links = {str(n): f"{UUID(int=1)}/{UUID(int=n + 1)}" for n in range(1, 4)}
        store.set("nightly_threads:PR-0001", {"bugs": links["3"], "bugs_calls": links})
        metrics = ReviewMetrics(
            calls=6,
            nightly_calls=6,
            batches=3,
            prompt_bytes=320000,
            model="gpt-6.3-astra",
            timed_calls=6,
            total_call_ms=102000,
            slowest_call_ms=28000,
        )
        reports = [
            {
                "round": 1,
                "role": role,
                "verdict": "changes_requested",
                "summary": "Inventory consistency needs attention.",
                "findings": [
                    "[High][Correctness] src/cart.ts:7 — Stock can go negative. "
                    "Fix: Reserve stock atomically. Verify: Place two concurrent orders."
                ],
            }
            for role in ("bugs", "quality")
        ]
        with store.db as db:
            db.execute(
                "UPDATE pr_reviews SET status='changes_requested',head_sha=?,base_sha=?,reviews=?,metrics=?,"
                "review_progress=?",
                (
                    "a" * 40,
                    "b" * 40,
                    json.dumps(reports),
                    metrics.record("changes_requested", now - 100, time.monotonic() - 90, now - 90),
                    json.dumps(
                        {
                            "batches": 3,
                            "completed": 3,
                            "files": 7,
                            "masked_lines": 0,
                            "omitted_files": 1,
                            "lock_files": 1,
                        }
                    ),
                ),
            )
        studio = conversations(config, store, now)
        before = state()
        assert len(before["queries"][0]["history"]) == 4
        assert before["incidents"][0]["timeline"]["steps"]
        first = before["pr_reviews"][0]["reviews"][0]["assessments"][0]
        request = {"id": first["id"], "previous": None, "decision": "confirmed"}
        assert save_assessment(config, request)
        return {
            **studio,
            "before": before,
            "request": request,
            "after": state(),
            "outcomes": outcomes(config),
        }


with tempfile.TemporaryDirectory() as directory:
    config = Config(data_dir=directory)
    page = frontend_page(ASSETS, "smoke")
    print(
        json.dumps(
            {
                "snapshot": snapshot(config),
                "studio": studio_snapshot(config),
                "review": populated_fixture(directory),
                "html": page.body.decode(),
                "policy": page.headers["content-security-policy"],
                "assets": {
                    "/assets/" + path.name: str(path)
                    for path in [*(ASSETS / name for name in FONT_NAMES), *(ASSETS / "web/assets").iterdir()]
                    if path.is_file()
                },
            }
        )
    )
