"""Limited PR coverage never relaxes the repair gate or publishes hidden source."""

import pytest

from opswatch.redact import redact_text
from opswatch.review_safety import MAX_PATCH_BYTES, prepare_review, safe_report_text

SECRET = "sensitive-sample-not-for-inference"


def patch(name, change, *, old=None):
    before = old or name
    return (
        f"diff --git a/{before} b/{name}\n--- a/{before}\n+++ b/{name}\n@@ -1,1 +1,2 @@\n-old()\n{change}\n"
    )


VISIBLE = patch("logic.py", "+def total(price, n):\n+    return price + n")


@pytest.mark.parametrize("allow_partial", [True, False])
def test_diff_markers_do_not_turn_decorators_into_addresses(allow_partial):
    raw = patch("views.py", '+@app.route("/health")\n+def health(): ...')
    result = prepare_review(raw, allow_partial=allow_partial)
    assert result.text == raw
    assert not result.limited


@pytest.mark.parametrize(
    "line",
    [
        "+owner+alerts@example.org",
        "-owner@example.org",
        " owner@example.org",
        "++@example.org",
        "--@example.org",
        '+@app.route("owner@example.org")',
        '-@app.route("owner@example.org")',
        f'+@app.route("ghp_{SECRET}")',
    ],
)
def test_diff_markers_do_not_exempt_sensitive_source_text(line):
    raw = patch("logic.py", f"{line}\n+keep()")
    result = prepare_review(raw, allow_partial=True)
    assert result.limited
    assert result.text == raw.replace(line, line[0] + "[line omitted]")
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


def test_decorator_handling_keeps_whole_block_secret_detection(monkeypatch):
    monkeypatch.setenv("SERVICE_PRIVATE_KEY", "+@one.example\n+@two.example")
    raw = patch("logic.py", "+@one.example\n+@two.example")
    result = prepare_review(raw + VISIBLE, allow_partial=True)
    assert result.text == VISIBLE
    assert result.limited


@pytest.mark.parametrize("address", ["+@example.org", "-@example.org"])
def test_free_text_and_reviewer_outputs_have_no_diff_markers(address):
    assert redact_text(address) == "[email redacted]"
    assert safe_report_text(address, 700) == "[redacted]"


@pytest.mark.parametrize(
    "value",
    [
        f'token = "{SECRET}"',
        f'password: "{SECRET}"',
        f'contact = "{SECRET}@example.org"',
        f'connection = "postgres://user:{SECRET}@db.example.org/db"',
        f'url = "https://user:{SECRET}@example.org"',
        f'print("ghp_{SECRET}")',
        f'print("sk-proj-{SECRET}")',
        f'print("github_pat_{SECRET}")',
        f'print("Bearer {SECRET}")',
        f'print("https://example.org?%74oken={SECRET}")',
    ],
)
def test_visible_changes_in_same_file_survive_hidden_lines(value):
    raw = patch("logic.py", f"+{value}\n+call_visible_code()")
    result = prepare_review(raw, allow_partial=True)
    assert result.limited
    assert SECRET not in result.text
    assert "+[line omitted]\n+call_visible_code()" in result.text
    assert len(result.text.splitlines()) == len(raw.splitlines())
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


def test_handles_configured_values_in_context_deletions_and_insertions(monkeypatch):
    monkeypatch.setenv("APP_AUTH_TOKEN", SECRET)
    raw = patch("logic.py", f" {SECRET}\n-{SECRET}\n+{SECRET}\n+call_visible_code()")
    result = prepare_review(raw, allow_partial=True)
    assert result.limited
    assert SECRET not in result.text
    assert " [line omitted]\n-[line omitted]\n+[line omitted]" in result.text
    assert SECRET not in safe_report_text(f"logic.py:9 returned {SECRET}", 600)


@pytest.mark.parametrize(
    "hidden",
    [
        patch(".env.production", "+" + SECRET),
        patch("deploy/.npmrc", "+" + SECRET),
        patch("file", "+" + SECRET, old="old/.env"),
        patch("public.txt", "+" + SECRET, old="config/credentials.json"),
        patch("keys/id_ed25519", "+" + SECRET),
        patch("some key.pem", "+" + SECRET),
        patch("code.py", f"+-----BEGIN OPENSSH PRIVATE KEY-----\n+{SECRET}"),
        patch("code.py", f"+{SECRET}\n+-----END PRIVATE KEY-----"),
        patch("code.py", f'+token =\n+  "{SECRET}"'),
        patch("code.py", f'+if request.token == "{SECRET}":\n+    return True'),
        patch("code.py", f'+password = """\n+{SECRET}\n+"""'),
        patch("config.yml", f"+secret: |\n+  {SECRET}"),
        patch("config.json", f'+"api_key":\n+  "{SECRET}"'),
        patch("code.py", f"+password = (\n+  '{SECRET}'\n+)"),
        patch("code.py", f"+password = '{SECRET}'"),
        patch("bad.py", f"+\x00{SECRET}"),
        patch("bad.py", f"+\ufffd{SECRET}"),
        patch("bad.py", "+" + SECRET).replace("@@\n", f"@@ token={SECRET}\n"),
        "diff --git a/file.bin b/file.bin\nBinary files a/file.bin and b/file.bin differ\n",
    ],
)
def test_unsafe_file_is_omitted_and_never_reviewed_on_its_own(hidden):
    with pytest.raises(ValueError) as error:
        prepare_review(hidden, allow_partial=True)
    assert SECRET not in str(error.value)
    result = prepare_review(hidden + VISIBLE, allow_partial=True)
    assert result.text == VISIBLE
    assert result.limited
    with pytest.raises(ValueError):
        prepare_review(hidden + VISIBLE, allow_partial=False)


def test_oversized_payload_prioritizes_source_code_without_splitting_a_file():
    docs = patch("docs/README.md", "+" + "é" * 40000)
    source = patch("src/app.py", "+" + "a" * 80000)
    result = prepare_review(docs + source + VISIBLE, allow_partial=True)
    assert result.text == source + VISIBLE
    assert result.limited
    assert len(result.text.encode()) <= MAX_PATCH_BYTES
    with pytest.raises(ValueError):
        prepare_review(docs + source + VISIBLE, allow_partial=False)


def test_small_safe_diff_retains_order_and_full_coverage():
    raw = patch("docs/README.md", "+feedback") + VISIBLE
    for partial in (False, True):
        result = prepare_review(raw, allow_partial=partial)
        assert result.text == raw
        assert not result.limited


@pytest.mark.parametrize(
    "secret",
    [
        f"sk-proj-{SECRET}",
        f"ghp_{SECRET}",
        f"password =\n{SECRET}",
        f"settings.token == '{SECRET}'",
        f"-----BEGIN PRIVATE KEY-----\n{SECRET}",
        f"{SECRET}@example.com",
    ],
)
def test_output_redaction_happens_before_storage_and_preserves_location(secret):
    assert safe_report_text("src/app.py:10 " + secret, 700) == "src/app.py:10 [redacted]"
