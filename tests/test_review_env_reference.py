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
