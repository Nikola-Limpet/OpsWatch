import json

import pytest

from opswatch.config import Config
from opswatch.redact import redact_text, sanitize
from opswatch.storage import Store
from opswatch.types import Observation


def test_nested_evidence_masks_credential_fields_without_hiding_identifiers():
    fields = {
        "accessKeyId": "sample-access",
        "private_key": "sample-private",
        "passphrase": "sample-phrase",
        "X-API-Key": "sample-key",
        "clientSecret": "sample-secret",
        "credentials": {"value": "sample-credential"},
        "Proxy-Authorization": "sample-auth",
    }
    context = {"key": "http", "session_id": "job-1", "status": 401, "author": "ops"}
    assert sanitize({"events": [fields, context]}) == {
        "events": [dict.fromkeys(fields, "[redacted]"), context]
    }


def test_serialized_and_inline_fields_preserve_quotes_and_surrounding_context():
    log = json.dumps({"privateKey": 'synthetic "quoted" value', "password": 123456, "status": 401})
    assert json.loads(redact_text(log)) == {
        "privateKey": "[redacted]",
        "password": "[redacted]",
        "status": 401,
    }
    assert redact_text("error password='two words' dsn=sample-db retry=1") == (
        "error password='[redacted]' dsn=[redacted] retry=1"
    )
    assert redact_text('password="clipped sample') == 'password="[redacted]"'
    assert redact_text("pwd=br[ack]ets&more&retry=1") == "pwd=[redacted]&retry=1"


@pytest.mark.parametrize(
    "credential",
    [
        "Bearer sample~part+/=",
        "Basic c2FtcGxl",
        "Token sample-key",
        'Token token="sample"',
        'Digest realm="test", response="sample"',
    ],
)
def test_authorization_masks_the_whole_value_and_preserves_other_headers(credential):
    message = f"HTTP 401\r\nProxy-Authorization: {credential}\r\nX-Request-Id: request-1"
    assert redact_text(message) == "HTTP 401\r\nProxy-Authorization: [redacted]\r\nX-Request-Id: request-1"


def test_inline_authorization_and_standalone_schemes():
    assert redact_text("authorization=Bearer demo~value status=401") == "authorization=[redacted] status=401"
    assert redact_text('"Authorization": Bearer sample') == '"Authorization": "[redacted]"'
    assert redact_text("denied Bearer demo~value, retry") == "denied [authorization redacted], retry"
    assert redact_text("Cookie: id=demo; other=sample\nTrace: 1") == "Cookie: [redacted]\nTrace: 1"
    assert redact_text("authorization=[redacted] status=401") == "authorization=[redacted] status=401"
    assert redact_text('"Authorization": Digest realm="example", response="demo"') == (
        '"Authorization": "[redacted]"'
    )


def test_environment_and_free_text_redactions_keep_normal_paths(monkeypatch):
    monkeypatch.setenv("PWD", "/work/sample")
    monkeypatch.setenv("SERVICE_PRIVATE_KEY", "synthetic-value")
    log = "/work/sample synthetic-value ops@example.test eyJdemo.payload.example rediss://demo@cache.test/0"
    assert redact_text(log) == (
        "/work/sample [redacted] [email redacted] [JWT redacted] [database URL redacted]"
    )


def test_url_redaction_preserves_host_and_unrelated_parameters_in_serialized_logs():
    url = (
        "https://demo:sample%40pass@example.test:443/orders?author=ops&access_token=sample-a"
        "&page=3&X-Amz-Signature=sample-b&api%5Fkey=sample-c&code=sample-d&sort=date#details"
    )
    log = json.dumps({"url": url, "status": 403})
    expected = (
        "https://[redacted]@example.test:443/orders?author=ops&access_token=[redacted]"
        "&page=3&X-Amz-Signature=[redacted]&api%5Fkey=[redacted]&code=[redacted]&sort=date#details"
    )
    result = redact_text(log)
    assert json.loads(result) == {"url": expected, "status": 403}
    assert redact_text(result) == result


def test_repeated_and_empty_query_parameters_do_not_consume_neighbors():
    assert redact_text("/search?token=&keyword=ops&sig=sample-a&sig=sample-b&codepage=3") == (
        "/search?token=&keyword=ops&sig=[redacted]&sig=[redacted]&codepage=3"
    )
    log = '{"url": "/?token=", "status": 401}'
    assert redact_text(log) == log
    assert redact_text('/?authCode="sample"&code_verifier=sample&ok=1') == (
        "/?authCode=[redacted]&code_verifier=[redacted]&ok=1"
    )


def test_long_quoted_message_is_not_a_field_name_and_limits_still_apply():
    message = 'message="' + "token." * 10_000 + '"'
    assert redact_text(message, 80) == message[:80]
    assert redact_text("token=" + "a" * 50_000 + " status=401", 19) == "token=[redacted] st"


def test_observation_and_delivery_error_are_redacted_before_storage(tmp_path):
    store = Store(str(tmp_path))
    try:
        item = Observation(
            "api",
            "http",
            "availability",
            False,
            "HTTP 403",
            {"url": "https://example.test/?signature=sample-a&page=2", "access_key": "sample-b"},
            immediate=True,
        )
        alert = store.observe(item, Config(data_dir=str(tmp_path)))
        assert alert["evidence"]["url"] == "https://example.test/?signature=[redacted]&page=2"
        store.retry(store.pending()[0]["id"], "Authorization: Token sample-c")
        assert "sample-" not in " ".join(store.db.iterdump())
    finally:
        store.close()


@pytest.mark.parametrize("prefix", ["ghp_", "github_pat_", "sk-proj-", "xoxb-", "sk_live_", "glpat-"])
def test_bare_provider_tokens_never_reach_evidence(prefix):
    token = prefix + "syntheticPrivateValue123"
    assert redact_text(f"before {token} after") == "before [redacted] after"
    assert token not in str(sanitize({"error": f"failure {token}"}))


def test_private_key_blocks_and_clipped_fragments_are_scrubbed_before_truncation():
    start = "-----BEGIN OPENSSH PRIVATE KEY-----"
    end = "-----END OPENSSH PRIVATE KEY-----"
    material = "example-private-content" * 100
    assert redact_text(f"before {start}\n{material}\n{end} after") == "before [redacted] after"
    assert redact_text(f"before {start}\n{material}") == "before [redacted]"
    assert redact_text(f"{material}\n{end} after") == "[redacted] after"


def test_secret_snapshot_is_local_to_each_operation_and_longer_values_win(monkeypatch):
    from opswatch import redact

    collect = redact._private_values
    calls = 0

    def snapshot():
        nonlocal calls
        calls += 1
        return collect()

    monkeypatch.setattr(redact, "_private_values", snapshot)
    prefix = "example-first-part"
    monkeypatch.setenv("ONE_TEST_SECRET", prefix)
    for suffix in ("-first-private-ending", "-rotated-private-ending"):
        long = prefix + suffix
        monkeypatch.setenv("TWO_TEST_SECRET", long)
        data = {"items": [{"x": f"{long} {prefix}"}] * 20}
        assert sanitize(data) == {"items": [{"x": "[redacted] [redacted]"}] * 20}
        assert redact.redact_diff(f"+{long}\n") == "+[redacted]\n"
    assert calls == 4


def test_sanitizing_batch_forgets_credentials_and_mutable_state_even_on_failure(monkeypatch):
    from opswatch import redact

    first = "synthetic-first-secret"
    second = "synthetic-rotated-secret"
    monkeypatch.setenv("TEST_SECRET", first)

    def interrupt_batch():
        with redact.sanitizing_batch():
            assert sanitize(first) == "[redacted]"
            assert sanitize(second) == second
            assert sanitize(second, depth=7) == "[truncated]"
            sample = {"detail": first}
            sanitize(sample)["detail"] = "changed"
            assert sanitize(sample) == {"detail": "[redacted]"}
            raise RuntimeError("interrupted batch")

    with pytest.raises(RuntimeError, match="interrupted batch"):
        interrupt_batch()

    monkeypatch.setenv("TEST_SECRET", second)
    assert sanitize(second) == "[redacted]"
    with redact.sanitizing_batch():
        assert sanitize(second) == "[redacted]"
        assert sanitize(first) == first


def test_custom_config_names_and_individual_probe_headers_are_redacted(tmp_path, monkeypatch):
    from opswatch.config import load_config

    name = "CUSTOM_DEMO_PROBE"
    url = "https://example.invalid/ping/unique-value"
    monkeypatch.setenv(name, '{"X-Probe": "example-header-value"}')
    monkeypatch.setenv("CUSTOM_DEMO_PING", url)
    path = tmp_path / "config.yaml"
    path.write_text(
        "heartbeat_url_env: CUSTOM_DEMO_PING\ntargets:\n"
        "  - {id: demo, name: Demo, kind: http, url: https://example.invalid, "
        "headers_env: CUSTOM_DEMO_PROBE}\n"
    )
    load_config(path)
    assert redact_text(f"failure example-header-value at {url}") == "failure [redacted] at [redacted]"
    monkeypatch.setenv(name, '{"X-Probe": "other-test-value"}')
    assert redact_text("other-test-value") == "[redacted]"


@pytest.mark.parametrize("invalid", ['{"missing-brace": 1', '["demo-header-entry"]'])
def test_invalid_header_configuration_remains_private_and_does_not_disable_other_masks(monkeypatch, invalid):
    from opswatch import redact

    monkeypatch.setattr(redact, "_HEADER_NAMES", {"PROBE_ONE", "PROBE_TWO"})
    monkeypatch.setenv("PROBE_ONE", invalid)
    monkeypatch.setenv("PROBE_TWO", '{"X-Probe": "other-probe-entry"}')
    assert redact_text(f"configuration {invalid} and other-probe-entry") == (
        "configuration [redacted] and [redacted]"
    )
