import json
import os
import subprocess
import sys
from contextlib import contextmanager
from urllib.parse import urlencode

import httpx
import pytest
import yaml

from opswatch.config import Config, Target
from opswatch.safety import relay_sso_challenge, safety_report


def check_settings(path, *, as_json=True):
    result = subprocess.run(
        [sys.executable, "-m", "opswatch", "--config", str(path), "safety", *(["--json"] if as_json else [])],
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    for private in ("private-marker", "TEST_SIGNING_SOURCE", "private.example.invalid", str(path.parent)):
        assert private not in result.stdout + result.stderr
    return result.returncode, json.loads(result.stdout) if as_json else result.stdout


def findings(config):
    return [item["check"] for item in safety_report(config)["findings"]]


@pytest.mark.parametrize(
    ("status", "issue"),
    [
        (200, "relay_access"),
        (401, None),
        (403, None),
        (302, "relay_unverified"),
        (500, "relay_unverified"),
        (None, "relay_unverified"),
    ],
)
def test_relay_check_is_opt_in_uses_no_credentials_and_never_reads_the_body(
    tmp_path, monkeypatch, status, issue
):
    origin = "https://private.example.invalid"
    monkeypatch.setenv("OPSWATCH_RELAY_URL", origin + "/")
    monkeypatch.setenv("OPSWATCH_RELAY_BRIDGE_TOKEN", "private-marker")
    monkeypatch.setenv("OPSWATCH_RELAY_BYPASS_TOKEN", "private-marker")
    requests = []

    @contextmanager
    def stream(method, url, **kwargs):
        assert method == "GET"
        assert kwargs == {
            "follow_redirects": False,
            "trust_env": False,
            "timeout": 5,
            "headers": {"Cache-Control": "no-cache, no-store", "Accept": "*/*"},
        }
        requests.append(url)
        if status is None:
            raise httpx.ConnectError("private-marker")
        yield httpx.Response(401 if url.endswith("/") else status, stream=httpx.ByteStream(b"private-marker"))

    monkeypatch.setattr(httpx, "stream", stream)
    config = Config(data_dir=str(tmp_path))
    assert not safety_report(config)["findings"]
    assert not requests
    report = safety_report(config, check_relay=True)
    assert requests == [origin + "/", origin + "/api/snapshot"]
    assert "private" not in json.dumps(report)
    expected = [issue, issue] if status is None else [issue] if issue else []
    assert [item["check"] for item in report["findings"]] == expected
    assert report["controls"]["relay"] == ("review" if issue else "anonymous_requests_denied")
    assert report["controls"]["relay_dashboard"] == ("unreachable" if status is None else "HTTP 401")
    assert report["controls"]["relay_snapshot"] == ("unreachable" if status is None else f"HTTP {status}")


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "http://public.invalid",
        "https://user@a.test",
        "https://a.test/?key=x",
        "https://a.test/private",
        "https://a.test:bad",
        "https://a.test\\@b.test",
    ],
)
def test_relay_origin_must_be_safe_before_anonymous_checks(tmp_path, monkeypatch, invalid):
    monkeypatch.setenv("OPSWATCH_RELAY_URL", invalid)
    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: pytest.fail("must not contact the relay"))
    report = safety_report(Config(data_dir=str(tmp_path)), check_relay=True)
    assert [item["check"] for item in report["findings"]] == ["relay_origin"]


def test_repair_model_check_is_local_and_does_not_print_the_diagnosis_model(tmp_path):
    config = Config(
        data_dir=str(tmp_path),
        agent={"provider": "openrouter", "model": "private-marker"},
        repair={"enabled": True},
    )
    assert findings(config) == ["repair_model"]
    assert "private-marker" not in json.dumps(safety_report(config))
    config.repair.model = "gpt-6.1-sol"
    assert findings(config) == []


def test_cli_does_not_create_data_or_contact_providers(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("targets: []\ndata_dir: missing-directory\n")
    path.chmod(0o600)
    code, report = check_settings(path)
    assert code == 0
    assert report == {
        "status": "ok",
        "controls": {
            "blocking_policy": "off",
            "repairs": "off",
            "ingest": "off",
            "nightly_trust": "author_only",
        },
        "findings": [],
    }
    assert list(tmp_path.iterdir()) == [path]


def test_invalid_configuration_stays_private(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("unknown: private-marker")
    code, report = check_settings(path)
    assert code == 2
    assert report["status"] == "unavailable"
    code, text = check_settings(tmp_path / "missing", as_json=False)
    assert code == 2
    assert "Could not inspect" in text


@pytest.mark.skipif(os.name != "posix", reason="Unix file permissions")
def test_permissions_are_reported_without_opening_or_repairing_storage(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("data_dir: state\n")
    dotenv = tmp_path / ".env"
    dotenv.write_text("TEST_SIGNING_SOURCE=private-marker")
    directory = tmp_path / "state"
    directory.mkdir()
    directory.chmod(0o750)
    files = [path, dotenv]
    for suffix in ("", "-wal", "-shm"):
        database = directory / f"opswatch.sqlite3{suffix}"
        database.write_text("private-marker")
        files.append(database)
    for file in files:
        file.chmod(0o640)
    before = [(f.stat().st_mode, f.read_bytes()) for f in files]
    code, report = check_settings(path)
    assert code == 1
    assert {item["check"] for item in report["findings"]} == {
        "configuration",
        "environment",
        "database",
        "database_wal",
        "database_shm",
        "data_directory",
    }
    assert before == [(f.stat().st_mode, f.read_bytes()) for f in files]
    assert directory.stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1"])
def test_ingest_secrets_are_scoped_to_enabled_targets_and_remain_private(tmp_path, monkeypatch, host):
    monkeypatch.setenv("SOURCE_ONE", "private-marker")
    monkeypatch.setenv("SOURCE_TWO", "private-marker")
    monkeypatch.delenv("SOURCE_THREE", raising=False)
    config = Config(
        data_dir=str(tmp_path),
        ingest={"enabled": True, "host": host},
        targets=[
            Target(
                id=f"site-{i}",
                name="Private",
                kind="http",
                url="https://example.invalid",
                ingest_secret_env=env,
                enabled=i < 3,
            )
            for i, env in enumerate(["SOURCE_ONE", "SOURCE_TWO", "SOURCE_THREE", "SOURCE_FOUR"])
        ],
    )
    report = safety_report(config)
    assert report["controls"]["ingest"] == "loopback"
    assert findings(config) == ["ingest_secret_shared", "ingest_secret_shared", "ingest_secret_missing"]
    assert "private-marker" not in json.dumps(report)
    assert "SOURCE_ONE" not in json.dumps(report)
    config.ingest.enabled = False
    assert findings(config) == []


def test_network_listener_and_remote_private_headers_are_reviewed(tmp_path):
    path = tmp_path / "config.yaml"
    payload = {
        "ingest": {"enabled": True, "host": "0.0.0.0"},
        "targets": [
            {
                "id": "site",
                "name": "Private",
                "kind": "http",
                "url": "http://user:private-marker@private.example.invalid",
                "headers_env": "TEST_SIGNING_SOURCE",
            }
        ],
    }
    path.write_text(yaml.safe_dump(payload))
    path.chmod(0o600)
    code, report = check_settings(path)
    assert code == 1
    assert [f["check"] for f in report["findings"]] == [
        "ingest_listener",
        "ingest_sources",
        "url_credentials",
        "probe_transport",
    ]
    code, text = check_settings(path, as_json=False)
    assert code == 1
    assert "site / probe_transport" in text


def test_dry_run_and_live_firewall_controls_have_distinct_review_steps(tmp_path, monkeypatch):
    monkeypatch.delenv("TEST_FIREWALL_TOKEN", raising=False)
    config = Config(
        data_dir=str(tmp_path),
        policy={"auto_block": True},
        repair={"enabled": True, "auto_fix": True},
        targets=[
            Target(
                id="loopback",
                name="Test",
                kind="http",
                url="http://127.0.0.1",
                headers_env="LOCAL_HEADERS",
                blocker={
                    "kind": "webhook",
                    "url": "https://example.invalid",
                    "token_env": "TEST_FIREWALL_TOKEN",
                },
            ),
            Target(
                id="app",
                name="Demo",
                kind="railway",
                project="p",
                service="s",
                blocker={"kind": "railway-edge", "permanent": True},
            ),
        ],
    )
    report = safety_report(config)
    assert report["controls"]["repairs"] == "automatic"
    assert report["controls"]["blocking_policy"] == "dry_run"
    assert report["findings"] == []
    config.policy.dry_run = False
    assert findings(config) == ["block_allowlist", "block_token_missing", "permanent_block"]
    config.policy.allow_cidrs = ["192.0.2.0/24"]
    monkeypatch.setenv("TEST_FIREWALL_TOKEN", "private-marker")
    config.targets[1].enabled = False
    assert findings(config) == []


@pytest.mark.parametrize("strict", [False, True])
async def test_safety_flags_full_access_nightly_routing(tmp_path, monkeypatch, capsys, strict):
    from contextlib import closing

    from opswatch.cli import execute, parser
    from opswatch.storage import Store

    monkeypatch.setenv("OPSWATCH_CODING_BACKEND", "t3-nightly")
    monkeypatch.setenv("OPSWATCH_NIGHTLY_REVIEW_PROJECT", "private-marker")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    config = Config(data_dir=str(tmp_path))
    config.repair.require_signed_commits = strict
    with closing(Store(tmp_path)) as store:
        report = safety_report(config)
        trust = "author_and_verified_personal_signatures" if strict else "author_only"
        assert report["controls"]["nightly_trust"] == trust
        warnings = [f for f in report["findings"] if f["check"].startswith("nightly_")]
        assert {f["check"] for f in warnings} == {"nightly_coding", "nightly_reviews"}
        assert all("full-access" in f["action"] and "prompt-only" in f["action"] for f in warnings)
        await execute(parser().parse_args(["doctor"]), config, store)
    text = capsys.readouterr().out
    assert text.count("backend: t3-nightly") == 2
    assert ("verified personal signatures" if strict else "author only") in text
    assert "~/.t3/bin/t3: missing" in text
    assert "private-marker" not in text


@pytest.mark.parametrize(
    "location,check",
    [
        ("https://user@id.invalid/sso/login?state=private", "relay_login_redirect"),
        ("https://id.invalid:bad/login", "relay_login_redirect"),
        ("https://id.invalid/login#private", "relay_login_redirect"),
        ("https://id.invalid/%6cogin", "relay_unverified"),
        ("https://id.invalid/sso-api/login", "relay_login_redirect"),
        ("https://id.invalid/LOGIN?" + "x" * 4096, "relay_login_redirect"),
        ("/login?next=private", "relay_login_redirect"),
        ("https://id.invalid/page?next=/login", "relay_unverified"),
        ("http://id.invalid/login", "relay_unverified"),
        ("https://[invalid", "relay_unverified"),
        ("https://vercel.com/sso-api?url=https://other.invalid/&nonce=private", "relay_login_redirect"),
        ("https://vercel.com.invalid/sso-api?url=https://example.invalid/&nonce=x", "relay_login_redirect"),
        ("https://vercel.com/sso-api?url=https://example.invalid/&nonce=&nonce=x", "relay_login_redirect"),
        ("https://vercel.com/sso-api?url=https://example.invalid/&nonce=", "relay_login_redirect"),
    ],
)
def test_login_redirect_is_distinct_but_never_proves_denial(tmp_path, monkeypatch, location, check):
    monkeypatch.setenv("OPSWATCH_RELAY_URL", "https://example.invalid")

    @contextmanager
    def stream(method, url, **kwargs):
        assert not kwargs["follow_redirects"]
        yield httpx.Response(302, headers={"location": location})

    monkeypatch.setattr(httpx, "stream", stream)
    report = safety_report(Config(data_dir=str(tmp_path)), check_relay=True)
    assert report["status"] == report["controls"]["relay"] == "review"
    assert [item["check"] for item in report["findings"]] == [check, check]
    assert not any(key.endswith("_challenge") for key in report["controls"])
    assert location not in json.dumps(report)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_json_followup_requires_two_https_urls_and_a_recognized_path(code):
    origin = "https://dashboard.invalid/"
    login = "https://id.invalid/SIGN-IN?return=private"
    assert relay_sso_challenge(origin, code, login)
    assert not relay_sso_challenge("http://localhost/", code, login)
    assert not relay_sso_challenge(origin, 200, login)
    for location in (
        login + "\n",
        "//id.invalid/login",
        "https://id.invalid\\other/login",
        "https://id%2einvalid/login",
        "https://id.invalid/path?source=/login",
        "https://id.invalid/login-page",
        "https://vercel.com/login",
    ):
        assert not relay_sso_challenge(origin, code, location)


@pytest.mark.parametrize(
    "second,issue",
    [
        (401, None),
        (403, None),
        (200, "relay_access"),
        (302, "relay_login_redirect"),
        (None, "relay_unverified"),
    ],
)
@pytest.mark.parametrize("challenge", [302, 303])
def test_safety_follows_up_challenge_only_on_original_path(tmp_path, monkeypatch, second, issue, challenge):
    origin = "https://private.example.invalid"
    monkeypatch.setenv("OPSWATCH_RELAY_URL", origin)
    visits = []

    @contextmanager
    def stream(method, url, **kwargs):
        assert not kwargs["follow_redirects"]
        assert not kwargs["trust_env"]
        assert method == "GET"
        assert url in (origin + "/", origin + "/api/snapshot")
        accept = kwargs["headers"]["Accept"]
        visits.append((url, accept))
        status = challenge if accept == "*/*" else second
        if status is None:
            raise httpx.ConnectError("private")
        location = "https://id.invalid/sso/login?state=private"
        if challenge == 302:
            location = "https://vercel.com/sso-api?" + urlencode({"url": url, "nonce": "private"})
        yield httpx.Response(status, headers={"location": location} if status in (302, 303) else {})

    monkeypatch.setattr(httpx, "stream", stream)
    report = safety_report(Config(data_dir=str(tmp_path)), check_relay=True)
    assert visits == [
        (origin + path, a) for path in ("/", "/api/snapshot") for a in ("*/*", "application/json")
    ]
    assert [f["check"] for f in report["findings"]] == ([issue, issue] if issue else [])
    for key in ["relay_dashboard", "relay_snapshot"]:
        assert report["controls"][key + "_challenge"] == f"HTTP {challenge}"
        assert report["controls"][key] == (f"HTTP {second}" if second else "unreachable")
    assert "private" not in json.dumps(report)
