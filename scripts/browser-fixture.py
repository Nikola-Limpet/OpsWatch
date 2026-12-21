"""Emit synthetic API responses and production HTML/CSP without listening on a socket."""

import json
import tempfile
import time
from contextlib import closing
from pathlib import Path

from opswatch.cloud_relay import ASSETS, CSP
from opswatch.config import Config
from opswatch.dashboard import snapshot
from opswatch.outcomes import outcomes
from opswatch.review_feedback import save_assessment
from opswatch.reviews import PullRequests
from opswatch.storage import Store
from opswatch.studio import studio_snapshot
from opswatch.web_assets import FONT_NAMES, frontend_page


def review_fixture(directory):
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
        return {**snapshot(config, include_feedback=True), "local_outcomes": True}

    with closing(Store(config.data_dir)) as store:
        PullRequests(config, store).enqueue("cart", 4)
        store.set("review_heartbeat", time.time())
        store.set("scan_advisories", {"status": "missing", "updated_at": None})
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
                "UPDATE pr_reviews SET status='changes_requested',head_sha=?,base_sha=?,reviews=?",
                ("a" * 40, "b" * 40, json.dumps(reports)),
            )
        before = state()
        first = before["pr_reviews"][0]["reviews"][0]["assessments"][0]
        request = {"id": first["id"], "previous": None, "decision": "confirmed"}
        assert save_assessment(config, request)
        return {"before": before, "request": request, "after": state(), "outcomes": outcomes(config)}


with tempfile.TemporaryDirectory() as directory:
    config = Config(data_dir=directory)
    print(
        json.dumps(
            {
                "snapshot": snapshot(config),
                "studio": studio_snapshot(config),
                "review": review_fixture(directory),
                "html": frontend_page(ASSETS, "smoke").body.decode(),
                "policy": CSP,
                "assets": {
                    "/assets/" + path.name: str(path)
                    for path in [*(ASSETS / name for name in FONT_NAMES), *(ASSETS / "web/assets").iterdir()]
                    if path.is_file()
                },
            }
        )
    )
