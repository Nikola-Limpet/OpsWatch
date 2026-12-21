"""Smoke-test the staged serverless application inside the relay-only venv."""

import asyncio
import os
import runpy
import secrets
import shutil
import sys
from contextlib import contextmanager, nullcontext
from importlib.metadata import distributions
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo


@contextmanager
def isolated_schema():
    if not (dsn := os.environ.get("OPSWATCH_TEST_DATABASE_URL")):
        yield None
        return
    name = f"test_relay_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(dsn, options=f"-c search_path={name}")
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


async def check_handoff(client, bridge, csrf, snapshot):
    async def sync(**payload):
        response = await client.post(
            "/api/bridge/sync", json=payload, headers={"Authorization": f"Bearer {bridge}"}
        )
        return response.raise_for_status().json()

    snapshot["review_repositories"] = [{"id": "cart", "github": "owner/cart"}]
    await sync(snapshot=snapshot)
    action = {"repository": "cart"}
    assert (await client.post("/api/scans", json=action)).status_code == 403
    request_id = str(uuid4())
    headers = {
        "Origin": "https://relay.invalid",
        "X-OpsWatch-CSRF": csrf,
        "X-OpsWatch-Request-ID": request_id,
    }
    for _ in range(2):
        reply = await client.post("/api/scans", json=action, headers=headers)
        assert reply.status_code == 202 and reply.json()["command_id"] == request_id
    command = (await sync())["command"]
    assert command["id"] == request_id and command["kind"] == "scan" and command["target"] == "cart"
    assert (await sync())["command"] is None
    result = {"id": request_id, "result": {"status": "queued"}, "error": None}
    assert (await sync(results=[result])) == {"acknowledged": [request_id], "command": None}
    receipt = (await client.get(f"/api/commands/{request_id}")).raise_for_status().json()
    assert receipt["state"] == "done" and receipt["result"] == result["result"]
    print("Verified a PostgreSQL scan request, idempotent retry, lease and receipt.")


async def check(stage, dsn):
    expected = set((stage / "requirements.txt").read_text().splitlines())
    installed = {f"{d.name.lower().replace('_', '-')}=={d.version}" for d in distributions()}
    assert len(expected) == 17 and installed == expected, installed ^ expected
    sys.path.insert(0, str(stage))
    from opswatch.cloud_store import PostgresRelay

    csrf, bridge = secrets.token_hex(), secrets.token_hex()
    os.environ.update(
        OPSWATCH_RELAY_DATABASE_URL=dsn or "unused",
        OPSWATCH_RELAY_BRIDGE_TOKEN=bridge,
        OPSWATCH_RELAY_CSRF_TOKEN=csrf,
    )
    from api.index import app

    if dsn:
        PostgresRelay(dsn).initialize()
    with nullcontext() if dsn else patch.object(PostgresRelay, "read_snapshot", return_value=(None, 0)):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://relay.invalid"
        ) as client:
            page = (await client.get("/")).raise_for_status()
            assert f'name="opswatch-csrf" content="{csrf}"' in page.text
            assert "__OPSWATCH_CSRF__" not in page.text and bridge not in page.text
            for asset in ("app.js", "app.css"):
                assert (await client.get(f"/assets/{asset}")).raise_for_status().content
            assert (await client.post("/api/bridge/sync", json={})).status_code == 401
            assert (await client.get("/api/outcomes")).status_code == 404
            assert (await client.post("/api/reviews/feedback", json={})).status_code == 404
            data = (await client.get("/api/snapshot")).raise_for_status().json()
            assert data["services"] == [] and data["monitor"]["status"] == "stale"
            if dsn:
                await check_handoff(client, bridge, csrf, data)
            print(f"Staged relay loaded with {len(installed)} pinned distributions.")


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    build = runpy.run_path(str(root / "scripts/build-cloud-dashboard.py"))["build"]
    stage = build(root)
    try:
        with isolated_schema() as test_database:
            asyncio.run(check(stage, test_database))
    finally:
        shutil.rmtree(stage)
