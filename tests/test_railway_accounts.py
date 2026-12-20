import asyncio
import json
import time
from urllib.parse import parse_qs

import httpx
import pytest

from opswatch import connectors
from opswatch.config import Account, Config, Target
from opswatch.railway_edge import RailwayEdge
from opswatch.storage import Store


def test_cli_backed_railway_account_refuses_a_different_logged_in_user(tmp_path, monkeypatch):
    folder = tmp_path / ".railway"
    folder.mkdir()
    path = folder / "config.json"
    path.write_text(json.dumps({"user": {"id": "example-app-user"}}))
    monkeypatch.setattr(connectors.Path, "home", lambda: tmp_path)
    account = Account(name="second", cli_user_id="second-user")
    with pytest.raises(ValueError, match="different account"):
        connectors.account_env("railway", account)
    path.write_text(json.dumps({"user": {"id": "second-user"}}))
    assert "RAILWAY_API_TOKEN" not in connectors.account_env("railway", account)


@pytest.mark.parametrize("switch", [False, True])
async def test_monitoring_pin_is_scoped_to_selected_reads_and_preserves_the_edge_account(
    tmp_path, monkeypatch, switch
):
    cli = tmp_path / ".railway" / "config.json"
    cli.parent.mkdir()
    cli.write_text(json.dumps({"user": {"id": "viewer"}}))
    monkeypatch.setattr(connectors.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("RAILWAY_API_TOKEN", "unrelated")
    monkeypatch.setenv("RAILWAY_TOKEN", "unrelated")
    monkeypatch.setenv("TEST_ACCOUNT", "original")
    selected = Target(
        id="selected",
        name="Selected",
        kind="railway",
        project="shop",
        service="web",
        logs=True,
        railway_monitor_cli_user_id="viewer",
    )
    other = selected.model_copy(update={"id": "other", "railway_monitor_cli_user_id": None, "logs": False})
    cfg = Config(
        data_dir=str(tmp_path),
        targets=[selected, other],
        railway_accounts=[Account(name="default", token_env="TEST_ACCOUNT")],
    )
    calls = []

    async def command(argv, env, **kwargs):
        assert "RAILWAY_TOKEN" not in env
        calls.append((argv[1], env.get("RAILWAY_API_TOKEN")))
        if switch:
            cli.write_text(json.dumps({"user": {"id": "another-user"}}))
        return "[]"

    def edge(request):
        assert request.headers["Authorization"] == "Bearer original"
        return httpx.Response(200, json={"data": {"read": True}})

    monkeypatch.setattr(connectors, "run", command)
    store = Store(cfg.data_dir)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(edge)) as client:
            collector = connectors.Collector(cfg, store, client)
            items, _ = await collector.railway(selected)
            assert calls == [("deployment", None)] + ([] if switch else [("logs", None)] * 2)
            if switch:
                assert [i.healthy for i in items if i.key.endswith("-logs")] == [False, False]
                with pytest.raises(ValueError, match="different account"):
                    await collector.railway(selected)
            await collector.railway(other)
            assert calls[-1] == ("deployment", "original")
            assert await RailwayEdge(cfg, client).query(selected, "query { read }", {}) == {"read": True}
            assert cfg.account_for(selected).token_env == "TEST_ACCOUNT"
    finally:
        store.close()


@pytest.mark.parametrize("value", ["", "viewer"])
def test_monitoring_pin_rejects_blank_or_non_railway_settings(value):
    with pytest.raises(ValueError, match="railway_monitor_cli_user_id"):
        Target(
            id="web", kind="http", name="Web", url="https://example.com", railway_monitor_cli_user_id=value
        )


async def test_saved_railway_account_is_used_instead_of_the_current_cli_login(tmp_path, monkeypatch):
    path = tmp_path / "example-app.json"
    path.write_text(
        json.dumps({"user": {"accessToken": "example-app-token", "tokenExpiresAt": time.time() + 600}})
    )
    account = Account(name="example-app", credentials_path=str(path))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "another-account")
    monkeypatch.setenv("RAILWAY_TOKEN", "another-project")
    async with httpx.AsyncClient() as client:
        env = await connectors.railway_account_env(account, client)
    assert env["RAILWAY_API_TOKEN"] == "example-app-token"
    assert "RAILWAY_TOKEN" not in env


async def test_expired_railway_session_refreshes_once_and_saves_rotated_credentials(tmp_path):
    path = tmp_path / "example-app.json"
    path.write_text(
        json.dumps({"user": {"accessToken": "old", "refreshToken": "refresh-old", "tokenExpiresAt": 1}})
    )
    account = Account(name="example-app", credentials_path=str(path))
    calls = []

    def refresh(request):
        assert str(request.url) == "https://backboard.railway.com/oauth/token"
        assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
        assert parse_qs(request.content.decode())["refresh_token"] == ["refresh-old"]
        calls.append(request)
        return httpx.Response(
            200, json={"access_token": "new", "refresh_token": "refresh-new", "expires_in": 3600}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(refresh)) as client:
        envs = await asyncio.gather(*(connectors.railway_account_env(account, client) for _ in range(3)))
    assert all(env["RAILWAY_API_TOKEN"] == "new" for env in envs)
    assert len(calls) == 1
    saved = json.loads(path.read_text())["user"]
    assert saved["refreshToken"] == "refresh-new"
    assert saved["tokenExpiresAt"] > time.time()
    assert path.stat().st_mode & 0o777 == 0o600


async def test_railway_refresh_failure_preserves_credentials_and_does_not_expose_them(tmp_path):
    path = tmp_path / "example-app.json"
    original = json.dumps(
        {"user": {"accessToken": "secret-access", "refreshToken": "secret-refresh", "tokenExpiresAt": 1}}
    )
    path.write_text(original)
    account = Account(name="example-app", credentials_path=str(path))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(503, text="secret-refresh"))
    ) as client:
        with pytest.raises(ValueError, match="HTTP 503") as error:
            await connectors.railway_account_env(account, client)
    assert "secret" not in str(error.value)
    assert path.read_text() == original
