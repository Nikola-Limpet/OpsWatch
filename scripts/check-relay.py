"""Smoke-test the staged serverless application inside the relay-only venv."""

import asyncio
import os
import runpy
import secrets
import shutil
import sys
from importlib.metadata import distributions
from pathlib import Path
from unittest.mock import patch

import httpx


async def check(stage):
    expected = set((stage / "requirements.txt").read_text().splitlines())
    installed = {f"{d.name.lower().replace('_', '-')}=={d.version}" for d in distributions()}
    assert len(expected) == 17 and installed == expected, installed ^ expected
    sys.path.insert(0, str(stage))
    from opswatch.cloud_store import PostgresRelay

    csrf = secrets.token_hex()
    os.environ.update(
        OPSWATCH_RELAY_DATABASE_URL="unused",
        OPSWATCH_RELAY_BRIDGE_TOKEN=secrets.token_hex(),
        OPSWATCH_RELAY_CSRF_TOKEN=csrf,
    )
    from api.index import app

    with patch.object(PostgresRelay, "read_snapshot", return_value=(None, 0)) as read:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://relay.invalid"
        ) as client:
            page = (await client.get("/")).raise_for_status()
            assert f'name="opswatch-csrf" content="{csrf}"' in page.text
            assert "__OPSWATCH_CSRF__" not in page.text
            data = (await client.get("/api/snapshot")).raise_for_status().json()
            assert data["services"] == [] and data["monitor"]["status"] == "stale"
            read.assert_called_once()


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    build = runpy.run_path(str(root / "scripts/build-cloud-dashboard.py"))["build"]
    stage = build(root)
    try:
        asyncio.run(check(stage))
    finally:
        shutil.rmtree(stage)
