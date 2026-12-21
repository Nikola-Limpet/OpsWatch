"""Limited PR coverage never relaxes the repair gate or publishes hidden source."""

import pytest

from opswatch.redact import redact_text
from opswatch.review_safety import MAX_PATCH_BYTES, NoVisibleChanges, prepare_review, safe_report_text

SECRET = "sensitive-sample-not-for-inference"


def patch(name, change, *, old=None):
    before = old or name
    return (
        f"diff --git a/{before} b/{name}\n--- a/{before}\n+++ b/{name}\n@@ -1,1 +1,2 @@\n-old()\n{change}\n"
    )


VISIBLE = patch("logic.py", "+def total(price, n):\n+    return price + n")


def test_exclusions_separate_binary_and_locally_filtered_files_without_disclosing_names():
    binary = "diff --git a/asset.bin b/asset.bin\nBinary files a/asset.bin and b/asset.bin differ\n"
    raw = VISIBLE + patch(".env", "+hidden()") + binary
    output = prepare_review(raw, allow_partial=True)
    counts = output.progress(1)
    assert counts["binary_files"] == counts["filtered_files"] == 1
    assert counts["omitted_files"] == 2
    assert output.batches == (VISIBLE,)
    assert "asset.bin" not in str(counts)
    assert ".env" not in str(counts)
    with pytest.raises(ValueError, match="safe complete review"):
        prepare_review(raw, allow_partial=False)


def test_each_patch_uses_one_fresh_set_of_private_values(monkeypatch):
    from opswatch import redact

    collect = redact._private_values
    captured = 0

    def snapshot():
        nonlocal captured
        captured += 1
        return collect()

    monkeypatch.setattr(redact, "_private_values", snapshot)
    for value in ("demo-synthetic-value-first", "another-synthetic-value"):
        monkeypatch.setenv("EXAMPLE_TEST_SECRET", value)
        raw = "".join(patch(f"part_{i}.py", f'+name = "{value}"\n+safe()') for i in range(60))
        result = prepare_review(raw, allow_partial=True)
        assert result.files == 60
        assert result.masked_lines == 60
        assert value not in str(result)
        assert result.batches[0].count("+safe()") == 60
    assert captured == 2


@pytest.mark.parametrize("allow_partial", [True, False])
def test_diff_markers_do_not_turn_decorators_into_addresses(allow_partial):
    raw = patch("views.py", '+@app.route("/health")\n+def health(): ...')
    result = prepare_review(raw, allow_partial=allow_partial)
    assert result.batches[0] == raw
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
    assert result.batches[0] == raw.replace(line, line[0] + "[line omitted]")
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


def test_decorator_handling_keeps_whole_block_secret_detection(monkeypatch):
    monkeypatch.setenv("SERVICE_PRIVATE_KEY", "+@one.example\n+@two.example")
    raw = patch("logic.py", "+@one.example\n+@two.example")
    result = prepare_review(raw + VISIBLE, allow_partial=True)
    assert result.batches[0] == VISIBLE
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
    assert SECRET not in result.batches[0]
    assert "+[line omitted]\n+call_visible_code()" in result.batches[0]
    assert len(result.batches[0].splitlines()) == len(raw.splitlines())
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


def test_handles_configured_values_in_context_deletions_and_insertions(monkeypatch):
    monkeypatch.setenv("APP_AUTH_TOKEN", SECRET)
    raw = patch("logic.py", f" {SECRET}\n-{SECRET}\n+{SECRET}\n+call_visible_code()")
    result = prepare_review(raw, allow_partial=True)
    assert result.limited
    assert SECRET not in result.batches[0]
    assert " [line omitted]\n-[line omitted]\n+[line omitted]" in result.batches[0]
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
    assert result.batches[0] == VISIBLE
    assert result.limited
    with pytest.raises(ValueError):
        prepare_review(hidden + VISIBLE, allow_partial=False)


def test_oversized_payload_covers_every_file_in_order():
    docs = patch("docs/README.md", "+" + "é" * 40000)
    source = patch("src/app.py", "+" + "a" * 80000)
    result = prepare_review(docs + source + VISIBLE, allow_partial=True)
    assert result.batches == (docs, source + VISIBLE)
    assert not result.limited
    assert all(len(batch.encode()) <= MAX_PATCH_BYTES for batch in result.batches)
    with pytest.raises(ValueError):
        prepare_review(docs + source + VISIBLE, allow_partial=False)


def test_small_safe_diff_retains_order_and_full_coverage():
    raw = patch("docs/README.md", "+feedback") + VISIBLE
    for partial in (False, True):
        result = prepare_review(raw, allow_partial=partial)
        assert result.batches[0] == raw
        assert not result.limited


def test_three_batches_compact_only_at_complete_hunk_boundaries_after_filtering(monkeypatch):
    from opswatch.review_safety import visible_lines

    monkeypatch.setenv("OPSWATCH_HIDDEN_SECRET", SECRET)
    first = patch("before.py", "+" + "a" * 84000)
    last = patch("after.py", "+" + "b" * 84000)
    header = "diff --git a/middle.py b/middle.py\nindex abc..def 100644\n--- a/middle.py\n+++ b/middle.py\n"
    one = "@@ -10 +11 @@\n-old()\n+" + "ខ" * 13000 + "\n"
    two = "@@ -88 +94,2 @@\n-earlier()\n+" + "c" * 39000 + f'\n+log("{SECRET}")\n'
    raw = first + header + one + two + last
    report = prepare_review(raw, allow_partial=True)
    assert report.files == 3
    assert report.masked_lines == 1
    assert report.omitted_files == 0
    assert not report.elided
    assert report.limited
    assert report.batches == (
        first + header + one,
        header + two.replace(f'log("{SECRET}")', "[line omitted]") + last,
    )
    assert all(len(batch.encode()) <= MAX_PATCH_BYTES for batch in report.batches)
    a, b = map(visible_lines, report.batches)
    assert a["middle.py", 10] == {"LEFT"}
    assert a["middle.py", 11] == {"RIGHT"}
    assert b["middle.py", 88] == {"LEFT"}
    assert b["middle.py", 94] == {"RIGHT"}
    assert a.keys().isdisjoint(b)
    assert ("middle.py", 95) not in b
    with pytest.raises(ValueError, match="single-review limit"):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize("case", ["header", "metadata", "unicode", "one-hunk"])
def test_no_extra_split_if_repeated_headers_exceed_budget_or_change_file_metadata(case):
    from opswatch.review_batches import pack_files

    header = "diff --git a/item.py b/item.py\n--- a/item.py\n+++ b/item.py\n"
    hunk = "@@ -1 +1 @@\n-x\n+" + "x" * 34000 + "\n"
    tail = "@@ -8 +8 @@\n-y\n+" + "y" * 34000 + "\n"
    first = patch("before.py", "+" + "a" * 90000)
    last = patch("after.py", "+" + "b" * 90000)
    if case == "header":
        header += "index " + "0" * 7400 + "\n"
    elif case == "metadata":
        header = header.replace("---", "old mode 100644\nnew mode 100755\n---")
    elif case == "unicode":
        hunk = hunk.replace("x" * 34000, "é" * 22000)
    else:
        tail = "+end" + "d" * 34000 + "\n"
    files = (first, header + hunk + tail, last)
    assert tuple(pack_files(files)) == files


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


def test_huge_utf8_line_is_covered_by_numbered_fragments_without_losing_characters():
    long_line = "xច🌿" * 52000 + "END"
    raw = patch("big.ts", "+" + long_line + "\n+after()")
    result = prepare_review(raw, allow_partial=True)
    assert not result.limited and len(result.batches) >= 3
    reconstructed = ""
    for batch in result.batches:
        assert len(batch.encode()) <= MAX_PATCH_BYTES
        assert batch.startswith("diff --git a/big.ts b/big.ts\n")
        for line in batch.splitlines():
            if line.startswith("@@") and "[line fragment" in line:
                assert f"byte {len(reconstructed.encode())}]" in line
            if line.startswith("+") and not line.startswith(("+++ ", "+after()")):
                reconstructed += line[1:]
    assert reconstructed == long_line
    assert "+after()" in result.batches[-1]


def test_split_hunk_keeps_correct_old_and_new_line_numbers():
    raw = (
        "diff --git a/work.py b/work.py\n--- a/work.py\n+++ b/work.py\n"
        "@@ -70,3 +100,3 @@ method\n"
        "-" + "x" * 70000 + "\n context\n+" + "y" * 70000 + "\n tail\n"
    )
    first, second = prepare_review(raw, allow_partial=True).batches
    assert "@@ -70,2 +100,1 @@\n-" in first
    assert first.endswith("\n context\n")
    assert "@@ -72,1 +101,2 @@\n+" in second
    assert second.endswith("\n tail\n")


@pytest.mark.parametrize("marker", ["", "\\ No newline at end of file\n"])
def test_paired_replacements_show_both_versions_and_preserve_every_utf8_byte(marker):
    old = "ខ" * 54000 + "old end"
    new = "🌿" * 41000 + "new end"
    raw = (
        "diff --git a/app.css b/app.css\n--- a/app.css\n+++ b/app.css\n@@ -2 +2 @@\n"
        f"-{old}\n{marker}+{new}\n{marker}"
    )
    batches = prepare_review(raw, allow_partial=True).batches
    assert len(batches) == 3
    before = after = ""
    for index, batch in enumerate(batches):
        assert len(batch.encode()) <= MAX_PATCH_BYTES
        if marker:
            assert batch.count(marker) == (2 if index == len(batches) - 1 else 0)
            batch = batch.replace(marker, "")
        header, deletion, addition = batch.splitlines()[-3:]
        assert header.startswith("@@ -2,1 +2,1 @@ [paired fragments")
        assert header.endswith(f"-{len(before.encode())} +{len(after.encode())}]")
        assert deletion.startswith("-")
        assert addition.startswith("+")
        before += deletion[1:]
        after += addition[1:]
    assert before == old
    assert after == new


def test_mode_changes_and_renames_do_not_require_partial_coverage():
    raw = (
        "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n"
        "diff --git a/a.py b/b.py\nsimilarity index 100%\nrename from a.py\nrename to b.py\n"
    )
    result = prepare_review(raw, allow_partial=True)
    assert not result.limited and result.batches == (raw,)


def test_local_input_limit_never_silently_reviews_a_prefix(monkeypatch):
    monkeypatch.setattr("opswatch.review_safety.MAX_DIFF_BYTES", len(VISIBLE.encode()) - 1)
    with pytest.raises(ValueError, match="local review limit"):
        prepare_review(VISIBLE, allow_partial=True)


def test_minified_paired_replacement_elides_unchanged_edges_into_single_batch():
    prefix = "a" * 10000 + "ខ" * 300 + ".before{display:flex}"
    suffix = ".after{gap:4px}" + "🌿" * 400 + "b" * 150000
    inserted = ".max-w-40{max-width:calc(var(--spacing) * 40)}"
    raw = (
        "diff --git a/app.css b/app.css\n--- a/app.css\n+++ b/app.css\n@@ -2 +2 @@\n"
        f"-{prefix}{suffix}\n+{prefix}{inserted}{suffix}\n"
    )
    result = prepare_review(raw, allow_partial=True)
    assert not result.limited
    assert len(result.batches) == 1
    batch = result.batches[0]
    assert len(batch.encode()) < 4096
    assert "[paired fragments at UTF-8 bytes -" in batch
    assert "unchanged edges elided]" in batch
    assert inserted in batch
    assert ".before{display:flex}" in batch
    assert ".after{gap:4px}" in batch


def test_minified_paired_replacement_with_large_middle_preserves_true_offsets():
    prefix = "p" * 20000
    suffix = "s" * 20000
    old_mid = "ខ" * 54000
    new_mid = "🌿" * 41000
    raw = (
        "diff --git a/app.css b/app.css\n--- a/app.css\n+++ b/app.css\n@@ -2 +2 @@\n"
        f"-{prefix}{old_mid}{suffix}\n+{prefix}{new_mid}{suffix}\n"
    )
    batches = prepare_review(raw, allow_partial=True).batches
    assert len(batches) >= 2
    first_header = [line for line in batches[0].splitlines() if line.startswith("@@ ")][0]
    expected_start = len(prefix.encode()) - 512
    assert f"-{expected_start} +{expected_start}; unchanged edges elided]" in first_header
    reconstructed_old = "".join(
        line[1:]
        for b in batches
        for line in b.splitlines()
        if line.startswith("-") and not line.startswith("--- ")
    )
    reconstructed_new = "".join(
        line[1:]
        for b in batches
        for line in b.splitlines()
        if line.startswith("+") and not line.startswith("+++ ")
    )
    assert old_mid in reconstructed_old
    assert new_mid in reconstructed_new


def test_minified_paired_replacement_preserves_differing_eof_newline_marker():
    prefix = "a" * 10000
    suffix = "b" * 150000
    marker = "\\ No newline at end of file\n"
    raw = (
        "diff --git a/app.css b/app.css\n--- a/app.css\n+++ b/app.css\n@@ -2 +2 @@\n"
        f"-{prefix}{suffix}\n{marker}+{prefix}.fix{{color:red}}{suffix}\n"
    )
    batches = prepare_review(raw, allow_partial=True).batches
    assert any(".fix{color:red}" in batch for batch in batches)
    assert batches[-1].count(marker) == 1
    assert f"{suffix[-50:]}\n{marker}+" in batches[-1]
    assert not batches[-1].endswith(marker)


@pytest.mark.parametrize("path", [".aws/credentials", "ops/.docker/config.json", ".kube/config"])
def test_service_credential_files_are_hidden_even_without_named_secrets(path):
    hidden = patch(path, f"+{SECRET}")
    result = prepare_review(hidden + VISIBLE, allow_partial=True)
    assert result.omitted_files == 1
    assert result.batches == (VISIBLE,)
    with pytest.raises(ValueError):
        prepare_review(hidden, allow_partial=False)


def test_only_new_provider_material_gets_a_warning_and_each_file_counts_once():
    replaced = patch("a.py", "+keep()").replace("-old()", "-ghp_deleted_sample")
    added = patch("b.py", "+ghp_first_sample\n+ghp_other_sample\n+keep()")
    key = patch("keys.pem", "+-----BEGIN PRIVATE KEY-----")
    result = prepare_review(replaced + added + key, allow_partial=True)
    assert result.flagged_files == 2
    assert result.masked_lines == 3
    assert result.omitted_files == 1
    assert "ghp_" not in str(result)
    assert "keys.pem" not in str(result)


def test_review_anchors_exclude_context_and_hidden_lines_and_keep_deletions_and_renames():
    from opswatch.review_safety import visible_locations

    batch = (
        "diff --git a/old.py b/new.py\nrename from old.py\nrename to new.py\n"
        "--- a/old.py\n+++ b/new.py\n@@ -40,2 +51,3 @@\n context\n-before\n+[line omitted]\n+after\n"
        "diff --git a/other.py b/other.py\n@@ -0,0 +1,2 @@\n+one\n+two\n"
    )
    assert visible_locations(batch) == {
        ("new.py", 0),
        ("old.py", 41),
        ("new.py", 53),
        ("other.py", 1),
        ("other.py", 2),
    }


def test_diff_sides_distinguish_replacements_and_leave_unaddressable_lines_unset():
    from opswatch.review_safety import visible_lines

    batch = (
        "diff --git a/old.py b/new.py\nrename from old.py\nrename to new.py\n@@ -4 +4 @@\n-a\n+b\n"
        "diff --git a/x.py b/x.py\n@@ -7,2 +7 @@\n-a\n-b\n+c\n"
    )
    assert visible_lines(batch) == {
        ("new.py", 0): set(),
        ("old.py", 4): set(),
        ("new.py", 4): {"RIGHT"},
        ("x.py", 7): {"LEFT", "RIGHT"},
        ("x.py", 8): {"LEFT"},
    }


@pytest.mark.parametrize("partial", [True, False])
def test_ordinary_auth_references_are_reviewable_without_exposing_literal_values(partial):
    raw = patch(
        "session.py",
        " password: str | None = None\n+def verify(token: str, secret: str) -> bool:\n"
        '+    token = request.headers.get("authorization")\n+    cookie = f"sid={val}"\n'
        "+    if token == expected:\n+        return True",
    )
    raw = raw.replace("@@ -1,1 +1,2 @@\n", "@@ -1,2 +1,6 @@ def verify(token: str) -> bool:\n")
    visible = prepare_review(raw, allow_partial=partial)
    assert visible.batches == (raw,) and not visible.limited


@pytest.mark.parametrize(
    "line",
    [
        'def verify(token: str = "sensitive-input") -> bool:',
        'token = request.headers.get("authorization", "sensitive-input")',
        'if token == "sensitive-input":',
        'token = request.headers.get("sensitive-input")',
        'cookie = f"sid=sensitive-input{val}"',
        'cookie = f"sid={val!s}"',
        "token = (",
        "password: str | None = None # sensitive-input",
    ],
)
def test_python_reference_exceptions_never_allow_values_or_continuations(line):
    raw = patch("session.py", f"+{line}\n+keep()")
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)
    limited = prepare_review(raw + VISIBLE, allow_partial=True)
    assert limited.limited and "sensitive-input" not in str(limited)


def test_exact_auth_shape_still_honors_environment_and_file_coverage(monkeypatch):
    raw = patch("session.py", "+if token == expected:\n+    keep()")
    monkeypatch.setenv("SECRET_FROM_ENV", "expected")
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)
    monkeypatch.delenv("SECRET_FROM_ENV")
    with pytest.raises(ValueError):
        prepare_review(raw.replace("session.py", "config.yaml"), allow_partial=False)


@pytest.mark.parametrize("address", ["alice@example.invalid", "test@test.example"])
def test_quoted_fixture_email_is_usable_only_in_tests_and_never_overrides_other_filters(address, monkeypatch):
    raw = patch("tests/account.py", f'+account(email="{address}")')
    assert prepare_review(raw, allow_partial=False).batches == (raw,)
    assert address not in redact_text(address)
    for changed in [
        raw.replace("tests/", "src/"),
        raw.replace("a/tests/", "a/src/"),
        raw.replace(address, "unrecognized@example.invalid"),
        raw.replace(address, address + ".com"),
        raw.replace(address, "alice@example.org"),
        raw.replace('email="', 'password="'),
        raw.replace('email="', 'email="owner@private.test", contact="'),
    ]:
        with pytest.raises(ValueError):
            prepare_review(changed, allow_partial=False)
    monkeypatch.setenv("OPS_API_SECRET", address)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize(
    "name",
    [
        "test/account.py",
        "src/__tests__/account.ts",
        "src/tests/a.js",
        "test_account.py",
        "src/a.spec.tsx",
        "a.test.mjs",
    ],
)
def test_fixture_address_allowed_in_test_paths(name):
    raw = patch(name, '+account(email="alice@example.invalid")')
    assert prepare_review(raw, allow_partial=False).batches == (raw,)


@pytest.mark.parametrize(
    "name", ["contest/a.py", "test_.py", "src/mytest_a.py", "a.spec.ts.bak", "a.test.json"]
)
def test_similarly_named_production_files_still_hide_addresses(name):
    raw = patch(name, '+account(email="alice@example.invalid")')
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


def test_built_assets_and_lockfiles_are_counted_without_crowding_out_source_changes():
    old = "x" * 70000
    new = "y" * 70000
    compiled = patch("dist/app.js", f"+{new}").replace("-old()", "-" + old)
    lockfile = patch("package-lock.json", "+generated()")
    sources = "".join(patch(f"src/{name}.js", f"+{name}()") for name in ("one", "two", "three"))
    result = prepare_review(compiled + lockfile + sources, allow_partial=True)
    assert result.limited
    assert result.files == 5
    assert result.omitted_files == 2
    assert result.generated_files == result.lock_files == 1
    assert result.batches == (sources,)
    config = patch("build/config.js", "+configure()")
    assert prepare_review(config, allow_partial=True).batches == (config,)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("auth.ts", "function verify(token: string) {"),
        ("auth.tsx", "export interface Auth { token: string; }"),
        ("auth.ts", "export type Auth = { token: AuthToken; secret: string };"),
        ("auth.ts", "export const verify = (token: string) => {"),
        ("auth.ts", "readonly token: string | null;"),
        ("auth.ts", "token?: string;"),
        ("auth.ts", "token: AuthToken,"),
        ("auth.js", 'const token = request.headers.get("Authorization");'),
        ("auth.js", "let token = req.headers['x-api-key'];"),
        ("auth.js", "const token = req.headers.authorization;"),
        ("auth.py", "def verify(token: AuthToken) -> bool:"),
        ("auth.py", "def verify(token: AuthToken,\n+           user: User) -> bool:"),
        ("auth.py", "async def verify(token: auth.AuthToken, user: User) -> Result:"),
        ("auth.py", "def verify(\n+    token: Optional[AuthToken],\n+) -> bool:"),
    ],
)
def test_nonliteral_auth_code_remains_visible(name, code):
    raw = patch(name, "+" + code)
    assert prepare_review(raw, allow_partial=False).batches == (raw,)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("api.ts", "export function authorize(token: Record<string, string>): Promise<Auth | null> {"),
        ("api.tsx", "readonly credentials: Record<string, Auth | null> | undefined;"),
        ("api.py", "def verify(token: str, user: User = None) -> Response:"),
        ("api.py", "if event.pushed or target.ingest_secret_env:"),
        ("api.py", "token = request.token if allowed else defaults.token"),
        ("api.py", 'if item["kind"] == "credential":'),
    ],
)
def test_structural_references_keep_independent_privacy_checks(name, code, monkeypatch):
    raw = patch(name, f"+{code}\n+    keep()")
    assert prepare_review(raw, allow_partial=False).batches == (raw,)
    monkeypatch.setenv("APP_PRIVATE_KEY", code)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)
    assert code not in str(prepare_review(raw + VISIBLE, allow_partial=True))


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("api.py", 'credentials = {k: values[k] for k in ("CODEX_HOME", "sensitive-input") if k in values}'),
        ("api.py", 'bridge_token = token if token is not None else secret("sensitive-input")'),
        ("api.py", 'AUTH = {"Authorization": "sensitive-input"}'),
        ("api.py", 'token = re.compile(r"[+#]sensitive-input", re.I)'),
        ("api.py", 'env = configure(Account(token_env="sensitive-input"))'),
        ("api.py", '"headers": {"token": "sensitive-input"},'),
        ("api.py", 'response.headers["authorization"] = prefix + "sensitive-input"'),
        ("api.py", 'assert "password=sensitive-input" in message'),
        ("api.tsx", "credential: ['sensitive-input', 'credentials'],"),
        ("api.tsx", "by_kind: { credential: 7, dependency: 4 },"),
        ("api.js", "csrf = get.value('sensitive-input');"),
    ],
)
@pytest.mark.parametrize("side", ["+", "-", " "])
def test_closed_expression_is_entirely_hidden_while_neighbors_survive(name, code, side):
    raw = patch(name, f"{side}{code}\n+keep()")
    result = prepare_review(raw, allow_partial=True)
    assert result.batches == (raw.replace(code, "[line omitted]"),)
    assert "sensitive-input" not in str(result)
    assert result.masked_lines == 1
    assert result.limited
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("api.py", 'credentials = {key: value for key, value in (\n+    ("user", "sensitive-input"),\n+)}'),
        ("api.py", 'token = re.compile(\n+    "sensitive-input"\n+)'),
        ("api.py", 'secret = load("ignored") # password = (\n+    "sensitive-input"\n+)'),
        ("api.py", 'key = get(token=\n+   "sensitive-input"\n+)'),
        ("api.py", 'token = """\n+sensitive-input\n+"""'),
        ("api.py", 'headers = {"token": "prefix"\n+           "sensitive-input"}'),
        ("api.py", 'token = load("sensitive-input"))'),
        ("api.py", 'token = load(); record("sensitive-input")'),
        ("api.py", 'token = load()  # log("sensitive-input")'),
        ("api.tsx", 'credential: [\n+    "sensitive-input",\n+],'),
        ("api.tsx", 'by_kind: { credential: \n+    "sensitive-input" },'),
        ("api.tsx", 'csrf = read.value(\n+    "sensitive-input"\n+);'),
        ("api.yml", "credentials: first\n+   sensitive-input"),
    ],
)
def test_continuations_never_expose_fragments_or_suggest_complete_coverage(name, code):
    raw = patch(name, f"+{code}\n+keep()")
    assert prepare_review(raw + VISIBLE, allow_partial=True).batches == (VISIBLE,)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


def test_git_truncated_function_context_is_distinct_from_source_code():
    signature = "def serve(token: str, credentials: Auth, location=None) ->"
    raw = patch("api.py", "+keep()").replace("@@\n", f"@@ {signature}\n")
    assert prepare_review(raw, allow_partial=False).batches == (raw,)
    for bad in (patch("api.py", f"+{signature}"), raw.replace("None", '"sensitive-input"')):
        with pytest.raises(ValueError):
            prepare_review(bad, allow_partial=False)
        assert "sensitive-input" not in str(prepare_review(bad + VISIBLE, allow_partial=True))


@pytest.mark.parametrize(
    "change",
    [
        '-    token = "prefix"\n+    placeholder = 1\n     # more below\n     r"sensitive-input"',
        '     token = "prefix"\n-    other()\n+\n+    f"sensitive-input"',
        '+    token = "prefix"\n-    unrelated()\n+    + "sensitive-input"',
    ],
)
def test_implicit_python_continuation_is_checked_on_each_side(change):
    raw = patch("api.py", change + "\n+keep()")
    assert prepare_review(raw + VISIBLE, allow_partial=True).batches == (VISIBLE,)


@pytest.mark.parametrize(
    "name,expression,tail",
    [
        ("auth.py", 'token=("partial")', '+ "private-tail",'),
        ("auth.py", 'token=str("partial")', '+ "private-tail",'),
        ("auth.py", 'tokens=["partial"]', '+ ["private-tail"],'),
        ("auth.py", 'return (token := "partial")', '+ "private-tail"'),
        ("auth.ts", 'tokens: ["partial"]', '.concat("private-tail"),'),
        ("auth.js", 'tokens: ["partial"]', '+ "private-tail",'),
    ],
)
def test_masking_an_expression_with_an_operator_continuation_withholds_the_whole_file(name, expression, tail):
    raw = patch(name, f"+    {expression}\n+        {tail}\n+keep()")
    with pytest.raises(NoVisibleChanges):
        prepare_review(raw, allow_partial=True)
    assert prepare_review(raw + VISIBLE, allow_partial=True).batches == (VISIBLE,)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)


@pytest.mark.parametrize(
    "name,change",
    [
        ("auth.py", '-token=load()\n+keep()\n # note\n \n     % "private-tail"'),
        ("auth.py", '+token=load()\n-unrelated()\n+    | {"value": "private-tail"}'),
        ("auth.py", ' tokens=["partial"]\n-  ["private-tail"]\n+keep()'),
        ("auth.tsx", '+tokens: ["partial"]\n+// note\n+  ?.concat("private-tail")'),
        ("auth.mjs", '-tokens: ["partial"]\n+unrelated()\n /* comment */\n   ("private-tail")'),
        ("auth.js", '+tokens: ["partial"]\n+/* comment\n+end */\n+ .concat("private-tail")'),
        ("auth.ts", '+tokens: ["partial"]\n+  ? "private-tail" : null'),
        ("auth.py", '+token=str("partial")\n+   if ready else "private-tail"'),
        ("auth.py", '+token=str("partial")\n+   "private-tail"'),
        ("auth.tsx", '+tokens: ["partial"]\n+  | ["private-tail"]'),
        ("auth.py", '+token=load()\n+    // len("private-tail")'),
    ],
)
def test_continuation_guards_survive_comments_and_edits_on_the_other_side(name, change):
    raw = patch(name, change + "\n+safe()")
    assert prepare_review(raw + VISIBLE, allow_partial=True).batches == (VISIBLE,)


@pytest.mark.parametrize("new,old", [("app.py", "app.txt"), ("app.js", "app.py")])
def test_renamed_source_cannot_use_an_unrecognized_side_to_clear_a_pending_value(new, old):
    raw = patch(new, '+token = "partial"\n+  # note\n+  + "private-tail"\n+safe()', old=old)
    assert prepare_review(raw + VISIBLE, allow_partial=True).batches == (VISIBLE,)


@pytest.mark.parametrize(
    "name,change",
    [
        ("auth.py", '+    token=load(),\n+    ["visible"],'),
        ("auth.ts", '+    tokens: ["partial"],\n+    [name]: "visible",'),
        ("auth.ts", '+const token = vault.get("partial");\n+["visible"].map(check);'),
    ],
)
def test_closed_items_preserve_independent_sibling_expressions(name, change):
    result = prepare_review(patch(name, change), allow_partial=True)
    assert result.masked_lines == 1
    assert "visible" in result.batches[0]
    assert "partial" not in result.batches[0]


@pytest.mark.parametrize("key", ["Authorization", "X-Api-Key", "Cookie", "access_token"])
def test_subscript_writes_are_screened_in_source_and_reports(key):
    value = f'headers["{key}"] = "{SECRET}"'
    assert SECRET not in redact_text(value)
    assert SECRET not in safe_report_text(value, 500)
    assert SECRET not in str(prepare_review(patch("net.ts", f"+{value};\n+send()"), allow_partial=True))


def test_generic_types_and_control_flow_never_bypass_independent_provider_detection():
    code = "function canAccess(token: Record<string, " + "ghp_" + SECRET + ">): Promise<Auth | null> {"
    result = prepare_review(patch("helpers.ts", f"+{code}\n+    keep()") + VISIBLE, allow_partial=True)
    assert result.flagged_files == 1
    assert SECRET not in str(result)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("auth.ts", 'function verify(token: string = "sensitive-input") {'),
        ("auth.ts", 'export interface Auth { token: "sensitive-input"; }'),
        ("auth.ts", "token: string; // sensitive-input"),
        ("auth.ts", 'token?: "sensitive-input";'),
        ("auth.js", 'const token = req.headers.get("Authorization") || "sensitive-input";'),
        ("auth.py", 'token: AuthToken = "sensitive-input",'),
        ("auth.py", "token: AuthToken, # sensitive-input"),
        ("auth.ts", "function verify(token: PrivateValue) {"),
        ("auth.py", "def verify(token: PrivateValue) -> bool:"),
    ],
)
def test_auth_reference_cannot_exempt_defaults_comments_or_configured_values(name, code, monkeypatch):
    monkeypatch.setenv("SERVICE_SECRET", "PrivateValue")
    raw = patch(name, "+" + code)
    with pytest.raises(ValueError):
        prepare_review(raw, allow_partial=False)
    visible = prepare_review(raw + VISIBLE, allow_partial=True)
    assert visible.limited
    assert "PrivateValue" not in str(visible)
    assert "sensitive-input" not in str(visible)


@pytest.mark.parametrize("name", ["package-lock.json", "dist/app.min.js"])
@pytest.mark.parametrize(
    "value, flagged",
    [
        ("eyJexample.example.example", 1),
        ("postgres://user:example@db.invalid/app", 1),
        ("mysql://localhost/db?password=example", 1),
        ("redis://db.invalid", 0),
    ],
)
def test_excluded_additions_count_strong_indicators(name, value, flagged):
    reviewed = prepare_review(patch(name, "+" + value) + VISIBLE, allow_partial=True)
    assert reviewed.flagged_files == flagged
    assert reviewed.batches == (VISIBLE,)
