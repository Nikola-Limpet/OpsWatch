"""Pinned large-diff fallback, exercised with fake GitHub and a local Git remote."""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from opswatch.process import MAX_OUTPUT, run
from opswatch.review_batches import MAX_DIFF_BYTES
from opswatch.review_fetch import Revision, fetch_diff

JOB = {"github": "owner/web", "number": 17}
ARGS = ["17", "--repo", JOB["github"]]
BASE, HEAD, ANCESTOR = "a" * 40, "b" * 40, "c" * 40
REVISION = Revision(BASE, HEAD, 2, "main", 2, 2)
PART = "diff --git a/app.py b/app.py\n@@ -1 +1 @@\n-x\n+y\n"
FULL = PART + PART.replace("app.py", "test.py")
ENV = {"GH_TOKEN": "synthetic-token", "PATH": os.environ["PATH"]}


async def test_complete_ordinary_diff_uses_only_the_existing_read():
    runner = AsyncMock(return_value=FULL)
    assert await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner) == FULL
    runner.assert_awaited_once_with(["gh", "pr", "diff", *ARGS, "--color", "never"], env=ENV, timeout=120)


@pytest.mark.parametrize(
    "initial",
    [
        PART,
        FULL.removesuffix("+y\n"),
        FULL[:-1],
        "",
        RuntimeError("HTTP 406: too many files"),
        RuntimeError("gh exceeded the output limit"),
    ],
)
async def test_pinned_fallback_for_missing_files_and_size_limits(initial):
    runner = AsyncMock(side_effect=[initial, ANCESTOR + "\n", "", "", f"{ANCESTOR}\n{HEAD}\n", FULL])
    assert await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner) == FULL
    _, compare, init, fetch, resolve, diff = runner.await_args_list
    assert compare.args[0][:4] == ["gh", "api", "--hostname", "github.com"]
    assert compare.args[0][4] == f"repos/owner/web/compare/{BASE}...{HEAD}?per_page=1"
    assert init.args[0][-3:] == ["init", "--bare", "--template="]
    assert fetch.args[0][-3:] == [
        "origin",
        f"{ANCESTOR}:refs/opswatch/ancestor",
        "refs/pull/17/head:refs/opswatch/head",
    ]
    assert resolve.args[0][-2:] == ["refs/opswatch/ancestor^{commit}", "refs/opswatch/head^{commit}"]
    assert "--no-recurse-submodules" in fetch.args[0]
    assert diff.args[0][-3:] == [ANCESTOR, HEAD, "--"]
    assert {"--no-textconv", "--no-ext-diff"} <= set(diff.args[0])
    assert diff.kwargs["stdout_limit"] == MAX_DIFF_BYTES
    assert diff.kwargs["env"]["GIT_ATTR_SOURCE"] == HEAD
    for call in (init, fetch, resolve, diff):
        argv = call.args[0]
        assert argv[0] == "git"
        assert "remote.origin.url=https://github.com/owner/web.git" in argv
        assert "credential.helper=!gh auth git-credential" in argv
        assert "core.hooksPath=/dev/null" in argv
        assert ENV["GH_TOKEN"] not in str(argv)
        assert call.kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https"
        assert call.kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
        assert call.kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
        assert call.kwargs["cwd"] == init.kwargs["cwd"]
        assert not Path(call.kwargs["cwd"]).exists()


@pytest.mark.parametrize("ancestor", ["", "null", "main", HEAD + "\n" + BASE, "--upload-pack=other"])
async def test_invalid_merge_base_never_reaches_git(ancestor):
    runner = AsyncMock(side_effect=[PART, ancestor])
    with pytest.raises(ValueError, match="merge base"):
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)
    assert runner.await_count == 2


@pytest.mark.parametrize(
    "github", ["owner/..", "owner/../other", "owner/repo?dest", "https://github.com/o/r"]
)
async def test_invalid_repository_never_reaches_cli(github):
    runner = AsyncMock()
    with pytest.raises(ValueError, match="destination"):
        await fetch_diff(dict(JOB, github=github), ["17", "--repo", github], ENV, REVISION, runner=runner)
    runner.assert_not_awaited()


async def test_non_size_errors_remain_retryable_without_fallback_or_private_details():
    runner = AsyncMock(side_effect=RuntimeError("HTTP 503 private diagnostic"))
    with pytest.raises(RuntimeError) as error:
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)
    assert runner.await_count == 1
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "result, error",
    [
        (PART, ValueError),
        (RuntimeError("git exceeded the output limit"), ValueError),
        (RuntimeError("private error"), RuntimeError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
)
async def test_incomplete_or_failed_git_diff_always_cleans_up(result, error):
    runner = AsyncMock(side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}", result])
    with pytest.raises(error) as exc:
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)
    assert "private" not in str(exc.value)
    assert not Path(runner.await_args.kwargs["cwd"]).exists()


@pytest.mark.parametrize("refs", [f"{HEAD}\n{HEAD}", f"{ANCESTOR}\n{BASE}", HEAD, ""])
async def test_moved_fork_ref_and_wrong_merge_base_are_rejected_before_diff(refs):
    runner = AsyncMock(side_effect=[PART, ANCESTOR, "", "", refs])
    with pytest.raises(ValueError, match="revision moved"):
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)
    assert runner.await_count == 5 and "rev-parse" in runner.await_args.args[0]


@pytest.mark.parametrize("alternative", [FULL, PART])
async def test_rename_representation_can_change_only_with_exact_provider_counts(alternative):
    rename = "diff --git a/app.py b/test.py\nsimilarity index 100%\nrename from app.py\nrename to test.py\n"
    runner = AsyncMock(side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}", rename, alternative])
    if alternative == PART:
        with pytest.raises(ValueError, match="does not cover all"):
            await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)
    else:
        assert await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner) == FULL
    assert "--no-renames" in runner.await_args.args[0] and runner.await_count == 7


async def test_alternate_representation_reconciles_binary_files_with_the_same_rename_policy():
    moved = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"
    removed = "diff --git a/old.py b/old.py\ndeleted file mode 100644\n@@ -1 +0,0 @@\n-x\n"
    added = "diff --git a/new.py b/new.py\nnew file mode 100644\n@@ -0,0 +1 @@\n+x\n"
    bundle = "diff --git a/app.css b/app.css\nBinary files a/app.css and b/app.css differ\n"
    alternative = removed + added + bundle
    files = "0\t1\told.py\x001\t0\tnew.py\x00"
    runner = AsyncMock(
        side_effect=[
            PART,
            ANCESTOR,
            "",
            "",
            f"{ANCESTOR}\n{HEAD}",
            moved + bundle,
            alternative,
            files + "-\t-\tapp.css\x00",
            files + "1\t1\tapp.css\x00",
        ]
    )
    revision = Revision(BASE, HEAD, 3, "main", 2, 2)
    assert await fetch_diff(JOB, ARGS, ENV, revision, runner=runner) == alternative
    for call in runner.await_args_list[-3:]:
        assert "--no-renames" in call.args[0]


async def test_large_stdout_allowance_does_not_expand_stderr():
    script = f"import sys; sys.stderr.buffer.write(b'x' * {MAX_OUTPUT + 1})"
    with pytest.raises(RuntimeError, match="exceeded the output limit"):
        await run([sys.executable, "-c", script], stdout_limit=MAX_DIFF_BYTES)


async def test_real_git_fallback_reads_over_four_mib_without_checking_out_or_diffing_base_tip(tmp_path):
    # Build a local fork point, then advance main independently of the PR.
    env = {**ENV, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    async def git(*args):
        return (await run(["git", *args], cwd=str(tmp_path), env=env)).strip()

    await git("init", "--template=", "-b", "main")
    await git("config", "user.name", "Test")
    await git("config", "user.email", "test@example.org")
    await git("config", "uploadpack.allowFilter", "true")
    await git("config", "uploadpack.allowAnySHA1InWant", "true")
    await git("commit", "--allow-empty", "-m", "start")
    ancestor = await git("rev-parse", "HEAD")
    (tmp_path / "unrelated").write_text("base only\n")
    await git("add", "unrelated")
    await git("commit", "-m", "move base")
    base = await git("rev-parse", "HEAD")
    await git("switch", "-c", "feature", ancestor)
    (tmp_path / ".gitattributes").write_text("*.bundle -diff\n")
    (tmp_path / "generated.bundle").write_text("generated text\n")
    await git("add", ".gitattributes", "generated.bundle")
    (tmp_path / "large.txt").write_text("x" * 1023 + "\n")
    with (tmp_path / "large.txt").open("a") as stream:
        stream.write(("z" * 1023 + "\n") * 4096 + "last line\n")
    await git("add", "large.txt")
    await git("commit", "-m", "large PR")
    head = await git("rev-parse", "HEAD")
    await git("update-ref", "refs/pull/17/head", head)
    await git("switch", "main")
    await git("branch", "-D", "feature")

    async def local(argv, **kwargs):
        if argv[:2] == ["gh", "pr"]:
            return ""
        if argv[:2] == ["gh", "api"]:
            return ancestor
        # Redirect only the transport so the production bare Git commands run unchanged.
        argv = [
            f"remote.origin.url={tmp_path.as_uri()}" if arg.startswith("remote.origin.url=") else arg
            for arg in argv
        ]
        kwargs["env"] = dict(kwargs["env"], GIT_ALLOW_PROTOCOL="file")
        result = await run(argv, **kwargs)
        assert not (Path(kwargs["cwd"]) / "large.txt").exists()
        return result

    patch = await fetch_diff(JOB, ARGS, env, Revision(base, head, 3, "main", 4099, 0), runner=local)
    assert len(patch) > MAX_OUTPUT
    assert "Binary files /dev/null and b/generated.bundle differ" in patch
    assert "generated text" not in patch
    assert "unrelated" not in patch
    assert patch.endswith("+last line\n")

    # GitHub's PR metadata counts text lines even for .gitattributes -diff files,
    # and prepare_review still marks the omitted binary-marked asset as partial.
    patch_with_github_counts = await fetch_diff(
        JOB, ARGS, env, Revision(base, head, 3, "main", 4100, 0), runner=local
    )
    assert patch_with_github_counts == patch
    from opswatch.review_safety import prepare_review

    prepared = prepare_review(patch_with_github_counts, allow_partial=True)
    assert prepared.limited is True
    assert prepared.omitted_files == 1


async def test_git_fallback_still_rejects_missing_file_even_when_binary_present():
    binary_only = "diff --git a/app.css b/app.css\nBinary files a/app.css and b/app.css differ\n"
    runner = AsyncMock(side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}\n", binary_only])
    with pytest.raises(ValueError, match="does not cover"):
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)


async def test_git_fallback_rejects_truncated_text_file_and_ambiguous_binary_name():
    truncated = (
        "diff --git a/x and b/y b/x and b/y\nBinary files a/x and b/y and b/x and b/y differ\n"
        "diff --git a/y b/y\n--- a/y\n+++ b/y\n"
    )
    attr_stat = "-\t-\tx and b/y\x001\t1\ty\x00"
    raw_stat = "1\t1\tx and b/y\x001\t1\ty\x00"
    runner = AsyncMock(
        side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}\n", truncated, attr_stat, raw_stat]
    )
    with pytest.raises(ValueError, match="does not cover"):
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)
    attr_call = runner.await_args_list[-1]
    assert attr_call.args[0][-1] == "--"
    assert attr_call.kwargs["env"]["GIT_ATTR_SOURCE"] == HEAD


@pytest.mark.parametrize(
    "bad_raw_stat",
    [
        "1\t1\tcafé\tfile.bundle\x001\t1\t\x00only-old\x00",
        "1\t1\tcafé\tfile.bundle",
        "1\t1\tcafé\tfile.bundle\x00",
        "1\t1\tcafé\tfile.bundle\x001\t1\twrong.py\x00",
        "1\t1\tcafé\tfile.bundle\x001\t1\tapp.py\x001\t1\tapp.py\x00",
        "1\t1\tcafé\tfile.bundle\x00-1\t1\tapp.py\x00",
        "1\t1\tcafé\tfile.bundle\x00１\t1\tapp.py\x00",
        "1\t1\tcafé\tfile.bundle\x001\t١\tapp.py\x00",
        "1\t1\tcafé\tfile.bundle\x000\t1\tapp.py\x00",
    ],
)
async def test_git_fallback_rejects_truncated_or_unterminated_numstat(bad_raw_stat):
    quoted_patch = (
        'diff --git "a/caf\\303\\251\\tfile.bundle" "b/caf\\303\\251\\tfile.bundle"\n'
        'Binary files /dev/null and "b/caf\\303\\251\\tfile.bundle" differ\n' + PART
    )
    attr_stat = "-\t-\tcafé\tfile.bundle\x001\t1\tapp.py\x00"
    runner = AsyncMock(
        side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}\n", quoted_patch, attr_stat, bad_raw_stat]
    )
    with pytest.raises(ValueError, match="does not cover"):
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)


async def test_git_fallback_rejects_missing_binary_record_or_cancelling_text_deficit():
    # Two binary-marked files, second truncated before its Binary files line.
    missing_second_binary = (
        "diff --git a/one.css b/one.css\nBinary files a/one.css and b/one.css differ\n"
        "diff --git a/two.css b/two.css\n"
    )
    attr_two_binary = "-\t-\tone.css\x00-\t-\ttwo.css\x00"
    raw_two_binary = "1\t1\tone.css\x001\t1\ttwo.css\x00"
    runner = AsyncMock(
        side_effect=[
            PART,
            ANCESTOR,
            "",
            "",
            f"{ANCESTOR}\n{HEAD}\n",
            missing_second_binary,
            attr_two_binary,
            raw_two_binary,
        ]
    )
    with pytest.raises(ValueError, match="does not cover"):
        await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner)

    # One binary-marked file + truncated text file whose deficit equals the binary adjustment.
    cancelling_patch = (
        "diff --git a/one.css b/one.css\nBinary files a/one.css and b/one.css differ\n"
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
    )
    attr_mixed = "-\t-\tone.css\x001\t1\tapp.py\x00"
    raw_mixed = "1\t1\tone.css\x001\t1\tapp.py\x00"
    runner = AsyncMock(
        side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}\n", cancelling_patch, attr_mixed, raw_mixed]
    )
    with pytest.raises(ValueError, match="does not cover"):
        await fetch_diff(JOB, ARGS, ENV, Revision(BASE, HEAD, 2, "main", 1, 1), runner=runner)


async def test_git_fallback_reconciles_git_quoted_binary_filenames():
    quoted_patch = (
        'diff --git "a/caf\\303\\251\\tfile.bundle" "b/caf\\303\\251\\tfile.bundle"\n'
        'Binary files /dev/null and "b/caf\\303\\251\\tfile.bundle" differ\n' + PART
    )
    attr_stat = "-\t-\tcafé\tfile.bundle\x001\t1\tapp.py\x00"
    raw_stat = "1\t1\tcafé\tfile.bundle\x001\t1\tapp.py\x00"
    runner = AsyncMock(
        side_effect=[PART, ANCESTOR, "", "", f"{ANCESTOR}\n{HEAD}\n", quoted_patch, attr_stat, raw_stat]
    )
    assert await fetch_diff(JOB, ARGS, ENV, REVISION, runner=runner) == quoted_patch
    attr_call, raw_call = runner.await_args_list[-2:]
    assert attr_call.kwargs["env"]["GIT_ATTR_SOURCE"] == HEAD
    assert "GIT_ATTR_SOURCE" not in raw_call.kwargs["env"]
