"""Large PRs must be screened as whole files before splitting the visible diff."""

import pytest

from opswatch.review_safety import MAX_PATCH_BYTES, prepare_review

LEFT = "SYNTHETIC_FIRST_HALF_3107"
RIGHT = "SYNTHETIC_SECOND_HALF_9253"


def added(path, lines):
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    )


def checked_batches(raw):
    result = prepare_review(raw, allow_partial=True)
    for batch in result.batches:
        assert 0 < len(batch.encode()) <= MAX_PATCH_BYTES
        assert LEFT not in batch
        assert RIGHT not in batch
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)
    return result


def test_large_utf8_hunk_preserves_all_changes_without_marking_partial():
    message = "ខ" * 40
    changes = [f'emit({n}, "{message}")' for n in range(1600)]
    raw = added("messages.py", changes)
    assert len(raw) < MAX_PATCH_BYTES < len(raw.encode())
    result = checked_batches(raw)
    assert not result.limited
    assert len(result.batches) > 1
    visible = [
        line[1:] for batch in result.batches for line in batch.splitlines() if line.startswith("+emit(")
    ]
    assert visible == changes


@pytest.mark.parametrize("configured", [True, False], ids=["environment", "provider-token"])
def test_secret_crossing_raw_byte_boundary_is_masked_before_splitting(configured, monkeypatch):
    if configured:
        monkeypatch.setenv("APP_AUTH_TOKEN", LEFT + RIGHT)
    prefix = "" if configured else "ghp_"
    changes = ["begin()", 'log("PLACEHOLDER")', *(f"process({n})" for n in range(10000)), "finish()"]
    template = added("commands.py", changes)
    # A premature byte slice would separate the two secret halves at the first batch boundary.
    start = template.index("PLACEHOLDER")
    padding = "x" * (MAX_PATCH_BYTES - start - len(prefix + LEFT))
    raw = template.replace("PLACEHOLDER", padding + prefix + LEFT + RIGHT + " " * 256)
    assert raw.index(RIGHT) == MAX_PATCH_BYTES
    assert len(next(line for line in raw.splitlines() if line.startswith("+log("))) > MAX_PATCH_BYTES
    result = checked_batches(raw)
    assert result.limited
    assert len(result.batches) > 1
    visible = "".join(result.batches)
    assert "+begin()" in visible
    assert "+finish()" in visible
    assert "+[line omitted]" in visible


@pytest.mark.parametrize(
    ("path", "opening", "closing"),
    [
        ("certs.txt", "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"),
        ("settings.yaml", "password: |", "enabled: true"),
        ("settings.yml", "password: first", "enabled: true"),
    ],
    ids=["private-key", "yaml-block-scalar", "yaml-plain-scalar"],
)
def test_multiline_value_hides_interior_batches_but_keeps_surrounding_files(path, opening, closing):
    filler = ["  " + "z" * 64] * (MAX_PATCH_BYTES // 64)
    hidden = added(path, [opening, *filler, "  " + LEFT + RIGHT, *filler, closing])
    assert hidden.index(LEFT) > MAX_PATCH_BYTES
    assert len(hidden) - hidden.index(RIGHT) > MAX_PATCH_BYTES
    assert_only_neighbors_reviewed(hidden)


def test_oversized_rename_still_checks_the_original_credential_path():
    old, new = "config/credentials.json", "demo/sample.json"
    additions = [f'+  "item{n}": "{LEFT + RIGHT}",\n' for n in range(2400)]
    hidden = (
        f"diff --git a/{old} b/{new}\nsimilarity index 92%\nrename from {old}\nrename to {new}\n"
        f"--- a/{old}\n+++ b/{new}\n@@ -1,2 +1,{len(additions) + 2} @@\n {{\n"
        + "".join(additions)
        + '   "existing": true\n'
    )
    assert len(hidden) > MAX_PATCH_BYTES
    assert_only_neighbors_reviewed(hidden)


def assert_only_neighbors_reviewed(hidden):
    before = added("first.py", ["begin()"])
    after = added("last.py", ["finish()"])
    result = checked_batches(before + hidden + after)
    assert result.limited
    assert "".join(result.batches) == before + after
    with pytest.raises(ValueError):
        prepare_review(hidden, allow_partial=True)
