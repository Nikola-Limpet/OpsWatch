"""Unchanged JavaScript environment references must not hide a reviewable repair."""

import pytest

from opswatch.review_safety import prepare_review

CONTEXT = ' const FALLBACK_BOT_TOKEN = process.env.TELEGRAM_BOT_TOKEN || "";'


def patch(line=CONTEXT, name="route.ts", old=None):
    before = old or name
    return (
        f"diff --git a/{before} b/{name}\n--- a/{before}\n+++ b/{name}\n"
        f"@@ -1,2 +1,2 @@\n{line}\n-before();\n+after();\n"
    )


@pytest.mark.parametrize("allow_partial", [False, True])
@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("route.ts", CONTEXT),
        ("server.js", "   const API_TOKEN = process.env.API_TOKEN;"),
        ("hook.tsx", " \tconst SECRET_KEY=process.env.KEY ?? '';"),
    ],
)
def test_empty_or_absent_fallback_in_unchanged_context_is_safe(name, line, allow_partial):
    raw = patch(line, name)
    result = prepare_review(raw, allow_partial=allow_partial)
    assert result.batches == (raw,)
    assert not result.limited


@pytest.mark.parametrize(
    "line",
    [
        "+" + CONTEXT[1:],
        "-" + CONTEXT[1:],
        CONTEXT.replace('""', '"synthetic-value"'),
        CONTEXT.replace('""', "getSecret()"),
        CONTEXT + " // synthetic-value",
        CONTEXT.replace("process.env.", "config."),
        CONTEXT.replace(";", " +"),
        CONTEXT.replace(";", "; other();"),
        CONTEXT + "\n+const API_TOKEN = 'synthetic-value';",
    ],
)
def test_changes_values_and_extra_source_still_block_full_review(line):
    raw = patch(line)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize(("old", "name"), [("a.txt", "a.ts"), ("a.ts", "a.txt"), ("a.yml", "a.yml")])
def test_require_source_extensions_on_both_sides(old, name):
    raw = patch(name=name, old=old)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize("secret", ["FALLBACK_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", CONTEXT + "\n-before();"])
def test_independently_detected_secret_is_never_exempt(monkeypatch, secret):
    monkeypatch.setenv("SERVICE_PRIVATE_KEY", secret)
    raw = patch()
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


_PYTHON_CONTEXT = "         if target.dsn_env:\n             dsn = secret(target.dsn_env)"


@pytest.mark.parametrize("allow_partial", [True, False])
def test_unchanged_python_dsn_reference_preserves_collector_evidence(allow_partial):
    raw = patch(_PYTHON_CONTEXT, "collector.py")
    result = prepare_review(raw, allow_partial=allow_partial)
    assert result.batches == (raw,)
    assert not result.limited


@pytest.mark.parametrize(
    "context",
    [
        "+    if target.dsn_env:",
        "-    dsn = secret(target.dsn_env)",
        '+    dsn = "postgresql://fake:synthetic@localhost/db"',
        '     dsn = secret("synthetic-value")',
        '     dsn = secret(target.dsn_env, "synthetic-value")',
        "     dsn = secret(target.dsn_env) # synthetic-value",
        "     dsn = secret(target.dsn_env) + other",
        "     if target.dsn_env: echo()",
        "     dsn = secret(target.dsn_env)\n+    password = 'synthetic-value'",
    ],
)
def test_dsn_values_changes_and_other_expressions_remain_protected(context):
    raw = patch(context, "collector.py")
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize("name,old", [("a.ts", None), ("a.py", "b.txt"), ("a.txt", "a.py")])
def test_require_python_on_both_sides_for_dsn_context(name, old):
    raw = patch(_PYTHON_CONTEXT, name, old=old)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize("secret", ["target.dsn_env", _PYTHON_CONTEXT])
def test_configured_secret_still_overrides_python_reference(monkeypatch, secret):
    monkeypatch.setenv("SERVICE_PRIVATE_KEY", secret)
    raw = patch(_PYTHON_CONTEXT, "collector.py")
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)
