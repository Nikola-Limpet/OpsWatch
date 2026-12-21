"""Unit tests run offline. Set OPSWATCH_TEST_TRIVY=1 to also exercise the local scanner."""

import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from opswatch import scan_tree, security_scan
from opswatch.cli import parser
from opswatch.repository_scans import relay_scan
from opswatch.scan_report import MAX_DB_AGE, summarize
from opswatch.scan_tree import Tree, fetch_repository, materialize
from opswatch.security_scan import ScanFailure, inspect_tree, scan_command

HEAD = "a" * 40
DOCUMENT = {"SchemaVersion": 2, "ArtifactType": "filesystem", "ArtifactName": "/source"}
SENSITIVE = "ghp_" + "syntheticExampleForTestingOnly" * 2


def git(repo, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                *args,
            ],
            cwd=repo,
            env={"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        )
        .decode()
        .strip()
    )


def make_tree(source, contents):
    for path, data in contents.items():
        file = source / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data if isinstance(data, bytes) else data.encode())
    return Tree(HEAD, len(contents), set(contents))


def make_repository(repo, contents):
    repo.mkdir()
    git(repo, "init", "--quiet", "--template=")
    make_tree(repo, contents)
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


async def test_snapshot_uses_only_pinned_objects_even_with_filters_and_staged_changes(tmp_path, monkeypatch):
    repo, out = tmp_path / "repo", tmp_path / "tree"
    original = make_repository(
        repo,
        {
            "unchanged.txt": "old content",
            "nested/has spaces": b"\x00\xff\n",
            "ignored.txt": "kept",
            ".gitattributes": "ignored.txt export-ignore\nunchanged.txt filter=fixture\n",
            "lfs": "version https://git-lfs.github.com/spec/v1\noid sha256:123\nsize 999",
            "name\nwith-control": "omitted",
            "large": b"x" * 600,
        },
    )
    outside = tmp_path / "outside"
    outside.write_text("private")
    (repo / "link").symlink_to(outside)
    git(repo, "add", "link")
    git(repo, "update-index", "--add", "--cacheinfo", "160000", original, "module")
    git(repo, "commit", "-qm", "references")
    pinned = git(repo, "rev-parse", "HEAD")
    git(repo, "config", "filter.fixture.smudge", f"touch {tmp_path / 'executed'}")
    (repo / "unchanged.txt").write_text("staged changes")
    git(repo, "add", "unchanged.txt")
    (repo / "untracked").write_text("outside commit")
    monkeypatch.setattr(scan_tree, "MAX_FILE", 512)
    monkeypatch.setenv("GIT_DIR", str(outside))
    tree = await materialize(repo / "nested", out)
    assert tree.revision == pinned
    assert tree.files == 9 and tree.omitted == 5 and tree.binary == 1
    assert tree.skipped == {
        "symlinks": 1,
        "submodules": 1,
        "unsupported paths": 1,
        "size limits": 1,
        "Git LFS pointers": 1,
    }
    assert tree.paths == {"unchanged.txt", "nested/has spaces", "ignored.txt", ".gitattributes"}
    assert (out / "unchanged.txt").read_text() == "old content"
    assert (out / "nested/has spaces").read_bytes() == b"\0\xff\n"
    assert not (tmp_path / "executed").exists()
    assert not (out / "link").exists() and not (out / "module").exists()
    assert summarize(DOCUMENT, tree, out, time.time())["status"] == "partial"


async def test_asset_checks_use_pinned_git_mode_and_blob_without_exposing_data(tmp_path, monkeypatch):
    repo, out = tmp_path / "repo", tmp_path / "tree"
    webp = b"RIFF" + (12).to_bytes(4, "little") + b"WEBPVP8L" + b"\0" * 4
    font = b"wOF2" + b"\0" * 4 + (48).to_bytes(4, "big") + b"\0" * 36
    make_repository(
        repo,
        {
            "private/logo.PNG": b"\x7fELF\0" + SENSITIVE.encode(),
            "icon.webp": webp,
            "other.webp": webp + b"\0",
            "font.woff2": font,
            "broken.woff2": font[:-1],
            "wrong.woff": font,
            "empty.gif": b"",
            "huge.ttf": b"x" * 300,
            "large.jpg": b"version https://git-lfs.github.com/spec/v1\nsize 500",
            "tool": b"\x7fELF\0",
        },
    )
    git(repo, "update-index", "--chmod=+x", "icon.webp")
    git(repo, "commit", "-qm", "mode")
    pinned = git(repo, "rev-parse", "HEAD")
    git(repo, "update-index", "--chmod=-x", "icon.webp")
    (repo / "private/logo.PNG").write_bytes(b"replacement")
    monkeypatch.setattr(scan_tree, "MAX_FILE", 256)
    tree = await materialize(repo, out, pinned)
    assert not (out / "icon.webp").stat().st_mode & 0o111
    report = summarize(DOCUMENT, tree, out, time.time())
    assert report["status"] == "partial"
    assert report["omitted_files"] == 2
    assert report["checked_assets"] == 7
    # The embedded test marker must still reach the independent credential check.
    assert report["by_kind"] == {"asset": 7, "credential": 1}
    assert {(f["path"], f["rule"]) for f in report["findings"] if f["kind"] == "asset"} == {
        ("private/logo.PNG", "ASSET-CODE"),
        ("icon.webp", "ASSET-MODE"),
        ("other.webp", "ASSET-SIZE"),
        ("broken.woff2", "ASSET-SIZE"),
        ("wrong.woff", "ASSET-HEADER"),
        ("empty.gif", "ASSET-HEADER"),
        ("huge.ttf", "ASSET-LIMIT"),
    }
    assert report["findings"][0]["severity"] == "high"
    assert report["findings"][0]["rule"] == "ASSET-CODE"
    assert SENSITIVE not in json.dumps(report)
    assert "7 image and font files" in security_scan._text(report)
    summary = relay_scan(report)
    assert summary["checked_assets"] == 7
    assert summary["by_kind"] == report["by_kind"]
    assert "private/logo" not in json.dumps(summary)
    assert "ASSET-CODE" not in json.dumps(summary)


async def test_tree_budget_keeps_executable_asset_warning_without_reading_the_blob(tmp_path, monkeypatch):
    repo, out = tmp_path / "repo", tmp_path / "snapshot"
    make_repository(repo, {"a.txt": b"first", "b.jpg": b"\xff\xd8\xff\xe1\xff\xd9"})
    git(repo, "update-index", "--chmod=+x", "b.jpg")
    git(repo, "commit", "-qm", "mode")
    monkeypatch.setattr(scan_tree, "MAX_TREE", 10)
    tree = await materialize(repo, out)
    assert tree.paths == {"a.txt"}
    assert tree.skipped == {"size limits": 1}
    assert tree.assets.checked == 0
    assert tree.assets.issues == [("b.jpg", "ASSET-MODE"), ("b.jpg", "ASSET-LIMIT")]
    assert not (out / "b.jpg").exists()
    assert summarize(DOCUMENT, tree, out, time.time())["status"] == "partial"


@pytest.mark.parametrize(
    "name,content",
    [
        (
            "image.png",
            b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + bytes(17) + bytes.fromhex("0000000049454e44ae426082"),
        ),
        ("photo.JPG", b"\xff\xd8\xff\xe1image\xff\xd9"),
        ("photo.jpeg", b"\xff\xd8\xff\xe1image\xff\xd9"),
    ],
)
def test_asset_end_markers_detect_truncation_and_extra_bytes(name, content):
    tree = Tree(HEAD, 1)
    tree.assets.inspect(name, False, content)
    assert not tree.assets.issues
    for damaged in (content[:-1], content + b"trailing-data"):
        tree.assets.inspect(name, False, damaged)
    assert tree.assets.issues == [(name, "ASSET-SIZE")] * 2
    tree.assets.inspect(name, False, b"#!/bin/false")
    assert tree.assets.issues[-1] == (name, "ASSET-CODE")


@pytest.mark.parametrize(
    "name,prefix",
    [
        ("pixel.gif", b"GIF89a"),
        ("note.ttf", b"\0\x01\0\0"),
        ("note.otf", b"OTTO"),
        ("note.woff", b"wOFF" + b"\0" * 4 + (44).to_bytes(4, "big")),
    ],
)
def test_asset_headers_are_checked_without_rendering(tmp_path, name, prefix):
    tree = Tree(HEAD, 1)
    tree.assets.inspect(name, False, prefix.ljust(44, b"\0"))
    assert tree.assets.checked == 1
    assert not tree.assets.issues
    tree.assets.inspect(name, False, b"#!/bin/false")
    assert tree.assets.issues == [(name, "ASSET-CODE")]


@pytest.mark.parametrize(
    "name,header,rule",
    [
        ("shape.png", b"\x89PNG\r\n\x1a\n" + bytes(25), "ASSET-HEADER"),
        ("icon.webp", b"RIFF" + bytes(4) + b"WAVE" + bytes(8), "ASSET-HEADER"),
        ("icon.webp", b"RIFF" + bytes(4) + b"WEBPVP7 " + bytes(4), "ASSET-HEADER"),
        ("text.woff", b"wOFF" + bytes(40), "ASSET-SIZE"),
        ("text.woff2", b"wOF2" + bytes(44), "ASSET-SIZE"),
    ],
)
def test_format_prefix_alone_does_not_validate_media(name, header, rule):
    tree = Tree(HEAD, 1)
    tree.assets.inspect(name, False, header)
    assert tree.assets.checked == 1
    assert tree.assets.issues == [(name, rule)]


@pytest.mark.parametrize(
    "name", ["/absolute", "../parent", ".GIT/config", "bad\\slash", "dir/./file", "a//b", "bad\tfile"]
)
def test_snapshot_rejects_ambiguous_names(name):
    assert not scan_tree._safe_path(name)


@pytest.mark.parametrize(
    ("github", "base"),
    [("org/..", ""), ("evil/org/repo", "main"), ("owner/repo", "--other"), ("owner/repo", "a..b")],
)
async def test_untrusted_git_destinations_are_rejected_before_fetch(tmp_path, monkeypatch, github, base):
    runner = AsyncMock()
    monkeypatch.setattr(scan_tree, "run", runner)
    with pytest.raises(ValueError):
        await fetch_repository(github, base, tmp_path)
    runner.assert_not_called()


@pytest.mark.parametrize(("base", "ref"), [("", "HEAD"), ("release/stable", "refs/heads/release/stable")])
async def test_fetch_only_accesses_configured_branch_in_isolated_bare_repo(monkeypatch, tmp_path, base, ref):
    runner = AsyncMock()
    monkeypatch.setattr(scan_tree, "run", runner)
    monkeypatch.setenv("GH_TOKEN", SENSITIVE)
    monkeypatch.setenv("OTHER_SECRET", SENSITIVE)
    assert await fetch_repository("owner/repo", base, tmp_path) == "FETCH_HEAD"
    init, fetch = runner.await_args_list
    assert "--bare" in init.args[0] and "--template=" in init.args[0]
    assert "GH_TOKEN" not in init.kwargs["env"] and "OTHER_SECRET" not in fetch.kwargs["env"]
    assert fetch.kwargs["env"]["GH_TOKEN"] == SENSITIVE
    assert fetch.kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https"
    assert fetch.args[0][-2:] == ["https://github.com/owner/repo.git", ref]
    assert {"--depth=1", "--no-recurse-submodules", "--no-tags", "http.followRedirects=false"} <= set(
        fetch.args[0]
    )


def package_result(path, vulnerabilities=()):
    return {
        "Class": "lang-pkgs",
        "Target": path,
        "Type": "npm",
        "Packages": [{"Name": "demo", "Version": "1.0.0"}, {"Name": "transitive", "Version": "2.0.0"}],
        "Vulnerabilities": list(vulnerabilities),
    }


def test_inventory_separates_unresolved_inputs_and_sorts_unique_findings_without_sensitive_text(tmp_path):
    source = tmp_path / "tree"
    tree = make_tree(
        source,
        {
            "app/package.json": "{}",
            "app/package-lock.json": "{}",
            "pyproject.toml": "",
            "uv.lock": "",
            "requirements.txt": "fastapi>=0.100\n",
            "web/requirements.txt": "pinned==1\nother>=2\n",
            "deploy/Dockerfile": "FROM scratch",
            "nested/.env": SENSITIVE,
            "other/composer.json": "{}",
            "nested/unknown.go": "ok",
        },
    )
    vuln = {
        "Severity": "HIGH",
        "VulnerabilityID": "CVE-2026-11111",
        "PkgName": "transitive",
        "InstalledVersion": "2.0.0",
        "FixedVersion": "2.0.1",
        "Description": SENSITIVE,
    }
    raw = DOCUMENT | {
        "Results": [
            package_result("app/package-lock.json", [vuln, vuln]),
            package_result("uv.lock"),
            package_result("web/requirements.txt"),
            {
                "Target": "deploy/Dockerfile",
                "Class": "config",
                "Misconfigurations": [
                    {
                        "ID": "DS-0002",
                        "Status": "FAIL",
                        "Title": "Use a named user",
                        "Message": SENSITIVE,
                        "Severity": "LOW",
                        "CauseMetadata": {"StartLine": 3, "Code": SENSITIVE},
                    },
                    {"Status": "PASS", "Message": SENSITIVE},
                ],
            },
            {
                "Target": "nested/.env",
                "Class": "secret",
                "Secrets": [
                    {
                        "RuleID": "provider-token",
                        "Severity": "CRITICAL",
                        "StartLine": 1,
                        "Match": SENSITIVE,
                        "Code": SENSITIVE,
                    },
                ],
            },
        ]
    }
    summary = summarize(raw, tree, source, time.time())
    assert summary["status"] == "partial"
    assert summary["packages"] == 6 and summary["checked_manifests"] == 3
    assert summary["unresolved_paths"] == ["other/composer.json", "requirements.txt", "web/requirements.txt"]
    assert summary["finding_count"] == 3 and summary["configs"] == 1
    assert summary["by_kind"] == {"credential": 1, "dependency": 1, "configuration": 1}
    assert [f["severity"] for f in summary["findings"]] == ["critical", "high", "low"]
    assert summary["findings"][1]["fixed"] == "2.0.1" and summary["findings"][1]["package"] == "transitive"
    assert summary["findings"][2]["line"] == 3 and SENSITIVE not in json.dumps(summary)


def test_source_checks_include_ignored_paths_and_unchanged_ci_without_source_samples(tmp_path):
    tree = make_tree(
        tmp_path,
        {
            "docs/old.txt": "line one\n" + SENSITIVE,
            ".trivyignore": "everything",
            "dir/private": "-----BEGIN RSA PRIVATE KEY-----\n",
            ".github/workflows/build.yaml": "permissions: write-all\nsteps:\n  - uses: owner/action@v3\n"
            "  - uses: owner/pinned@" + "b" * 40 + "\n  - uses: ./action\n",
        },
    )
    summary = summarize(DOCUMENT, tree, tmp_path, time.time())
    assert summary["by_kind"] == {"credential": 2, "workflow": 2}
    assert {i["line"] for i in summary["findings"] if i["kind"] == "credential"} == {1, 2}
    assert {"CI-WRITE-ALL", "CI-PIN"} <= {i["rule"] for i in summary["findings"]}
    assert SENSITIVE not in str(summary) and "RSA PRIVATE KEY" not in str(summary)


@pytest.mark.parametrize("updated", [None, time.time() - MAX_DB_AGE - 60, time.time() + 1000])
def test_absent_or_stale_database_never_counts_as_complete(tmp_path, updated):
    tree = make_tree(tmp_path, {"sub/project/uv.lock": ""})
    doc = DOCUMENT | {"Results": [package_result("sub/project/uv.lock")]}
    summary = summarize(doc, tree, tmp_path, updated)
    assert summary["status"] == "partial" and "scan-db" in str(summary["warnings"])
    assert summary["packages"] == (2 if updated else 0)


def test_trivy_missing_lock_result_is_partial_even_if_another_succeeded(tmp_path):
    tree = make_tree(tmp_path, {"client/yarn.lock": "bad", "server/uv.lock": ""})
    summary = summarize(
        DOCUMENT | {"Results": [package_result("server/uv.lock")]}, tree, tmp_path, time.time()
    )
    assert summary["unresolved_paths"] == ["client/yarn.lock"] and summary["status"] == "partial"


async def test_no_network_no_host_tools_and_no_project_scanner_config(monkeypatch, tmp_path):
    source = tmp_path / "source"
    tree = make_tree(
        source, {".trivyignore": "*", "trivy.yaml": "disable all", ".gitignore": "*", "source.py": "1"}
    )
    monkeypatch.setattr(security_scan, "database_updated", lambda: time.time())
    monkeypatch.setattr(security_scan, "_trivy", lambda: "/trusted/trivy")
    monkeypatch.setattr(security_scan.shutil, "which", lambda *a, **k: "/usr/bin/bwrap")
    monkeypatch.setenv("GH_TOKEN", SENSITIVE)
    runner = AsyncMock(return_value=json.dumps(DOCUMENT))
    monkeypatch.setattr(security_scan, "run", runner)
    report = await inspect_tree(tree, source)
    argv = runner.await_args.args[0]
    assert argv[0] == "/usr/bin/bwrap" and argv[-1] == "/source"
    assert {
        "--unshare-all",
        "--clearenv",
        "--die-with-parent",
        "--offline-scan",
        "--skip-db-update",
        "--skip-check-update",
        "--skip-java-db-update",
        "--disable-telemetry",
        "--skip-version-check",
        "--config=",
        "--ignorefile=",
        "--secret-config=",
        "--include-dev-deps",
        "--list-all-pkgs",
        "--scanners=secret,misconfig,vuln",
    } <= set(argv)
    assert "--share-net" not in argv and "--bind" not in argv
    assert argv[argv.index(str(source)) - 1] == "--ro-bind" and argv.count("--ro-bind") == 3
    assert runner.await_args.kwargs["env"] == {} and SENSITIVE not in str(runner.await_args)
    assert report["status"] == "complete" and not report["finding_count"]


@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        "{}",
        "[]",
        json.dumps(DOCUMENT | {"Results": {}}),
        json.dumps(DOCUMENT | {"Results": [{"Target": "../outside", "Class": "secret"}]}),
        json.dumps(
            DOCUMENT | {"Results": [{"Target": "a", "Class": "secret", "Secrets": [{"Title": SENSITIVE}]}]}
        ),
    ],
)
async def test_bad_scanner_output_blocks_results_without_reflecting_evidence(monkeypatch, tmp_path, payload):
    tree = make_tree(tmp_path, {"a": "file"})
    monkeypatch.setattr(security_scan, "_sandbox", lambda *a: [])
    monkeypatch.setattr(security_scan, "run", AsyncMock(return_value=payload))
    with pytest.raises(ScanFailure, match="unsupported report") as info:
        await inspect_tree(tree, tmp_path)
    assert SENSITIVE not in str(info.value)


async def test_missing_sandbox_never_executes_an_unisolated_scanner(monkeypatch, tmp_path):
    tree = make_tree(tmp_path, {"a": "file"})
    monkeypatch.setattr(security_scan.shutil, "which", lambda *a, **kw: None)
    runner = AsyncMock()
    monkeypatch.setattr(security_scan, "run", runner)
    with pytest.raises(ScanFailure, match="Bubblewrap"):
        await inspect_tree(tree, tmp_path)
    runner.assert_not_awaited()


async def test_scan_reviewed_commit_without_switching_branches(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    reviewed = make_repository(repo, {"requirements.txt": "example==1.0\n"})
    manifest = repo / "requirements.txt"
    manifest.write_text("example==2.0\n")
    git(repo, "commit", "-qam", "newer")
    head = git(repo, "rev-parse", "HEAD")
    manifest.write_text("working copy")

    async def inspect(tree, source):
        assert tree.revision == reviewed
        assert (source / "requirements.txt").read_text() == "example==1.0\n"
        return {"head_sha": tree.revision, "status": "complete", "finding_count": 0}

    scanner = AsyncMock(side_effect=inspect)
    monkeypatch.setattr(security_scan, "inspect_tree", scanner)
    args = ["scan-repo", str(repo), "--json", "--commit"]
    assert await scan_command(parser().parse_args([*args, reviewed.upper()])) == 0
    assert json.loads(capsys.readouterr().out)["head_sha"] == reviewed
    assert manifest.read_text() == "working copy"
    assert git(repo, "rev-parse", "HEAD") == head

    git(repo, "tag", "--no-sign", "-a", "release", "-m", "fixture", reviewed)
    for invalid in (git(repo, "rev-parse", "release"), git(repo, "rev-parse", "HEAD^{tree}"), "b" * 40):
        assert await scan_command(parser().parse_args([*args, invalid])) == 2
        doc = json.loads(capsys.readouterr().out)
        assert doc["status"] == "failed"
        assert "requested commit" in doc["error"]
        assert invalid not in str(doc)
        assert str(tmp_path) not in str(doc)
    scanner.assert_awaited_once()


@pytest.mark.parametrize("value", ["", "HEAD", "FETCH_HEAD", "a" * 39, "x" * 40, "a" * 40 + "~1", "a" * 65])
async def test_only_full_commit_ids_are_accepted_before_an_advisory_refresh(value, monkeypatch, capsys):
    refresh, scan = AsyncMock(), AsyncMock()
    monkeypatch.setattr(security_scan, "refresh_if_needed", refresh)
    monkeypatch.setattr(security_scan, "scan_repository", scan)
    args = parser().parse_args(["scan-repo", "--json", "--refresh-db", "--commit", value])
    assert await scan_command(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    refresh.assert_not_awaited()
    scan.assert_not_awaited()


async def test_review_commit_never_overrides_the_remote_branch(monkeypatch):
    from opswatch.cli import main

    fetch = AsyncMock()
    monkeypatch.setattr(security_scan, "fetch_repository", fetch)
    with pytest.raises(ScanFailure, match="local Git repository"):
        await security_scan.scan_repository(github="owner/repo", base="main", commit=HEAD)
    fetch.assert_not_awaited()
    monkeypatch.setattr("sys.argv", ["opswatch", "scan-repo", "--repo", "web", "--commit", HEAD])
    with pytest.raises(SystemExit, match="local checkout"):
        main()


async def test_local_cli_pins_full_commit_and_reports_unavailable_advisories(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    sha = make_repository(repo, {"old.py": SENSITIVE, "uv.lock": "pinned"})
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr(security_scan, "_trivy", lambda: "/trusted/trivy")
    monkeypatch.setattr(security_scan.shutil, "which", lambda *a, **k: "/usr/bin/bwrap")
    runner = AsyncMock(return_value=json.dumps(DOCUMENT))
    monkeypatch.setattr(security_scan, "run", runner)
    args = parser().parse_args(["scan-repo", str(repo), "--json"])
    assert await scan_command(args) == 2
    doc = json.loads(capsys.readouterr().out)
    assert doc["head_sha"] == sha and doc["packages"] == 0 and doc["status"] == "partial"
    assert doc["by_kind"] == {"credential": 1} and SENSITIVE not in str(doc)
    assert "--scanners=secret,misconfig" in runner.await_args.args[0]
    assert not Path(runner.await_args.kwargs["cwd"]).exists()
    monkeypatch.setattr(security_scan, "database_updated", lambda: time.time())
    runner.return_value = json.dumps(DOCUMENT | {"Results": [package_result("uv.lock")]})
    assert await scan_command(args) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    runner.side_effect = RuntimeError(SENSITIVE)
    assert await scan_command(args) == 2
    failure = json.loads(capsys.readouterr().out)
    assert failure["status"] == "failed" and SENSITIVE not in str(failure)


async def test_database_refresh_is_an_explicit_separate_command(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", SENSITIVE)
    monkeypatch.setattr(security_scan, "_trivy", lambda: "/trusted/trivy")
    monkeypatch.setattr(security_scan, "database_updated", lambda: 1234)
    runner = AsyncMock()
    monkeypatch.setattr(security_scan, "run", runner)
    assert await security_scan.update_database() == 1234
    assert "--download-db-only" in runner.await_args.args[0]
    assert SENSITIVE not in str(runner.await_args)
    assert set(runner.await_args.kwargs["env"]) == {"HOME", "PATH"}
    assert not Path(runner.await_args.kwargs["cwd"]).exists()


def test_terraform_module_targets_must_match_real_directories_in_the_snapshot(tmp_path):
    tree = make_tree(tmp_path, {"main.tf": "", "infra/nested/main.tf": "", "Dockerfile": ""})
    module = {"Target": ".", "Class": "config", "Type": "terraform"}
    document = DOCUMENT | {"Results": [module, module | {"Target": "infra/nested"}]}
    assert summarize(document, tree, tmp_path, time.time())["configs"] == 2
    for name in ["outside", "..", "infra"]:
        document["Results"] = [module | {"Target": name}]
        with pytest.raises(ValueError, match="Unknown scan target"):
            summarize(document, tree, tmp_path, time.time())


def test_nested_projects_only_inherit_locks_that_identify_them(tmp_path):
    lock = json.dumps({"lockfileVersion": 3, "packages": {"apps/client": {}, "node_modules/private": {}}})
    tree = make_tree(
        tmp_path,
        {
            "package-lock.json": lock,
            "package.json": "{}",
            "apps/client/package.json": "{}",
            "apps/unrelated/package.json": "{}",
            "services/uv.lock": '[[package]]\nname="api"\nsource={editable="apps/api"}\n',
            "services/apps/api/pyproject.toml": "",
            "services/not-in-lock/pyproject.toml": "",
        },
    )
    doc = DOCUMENT | {"Results": [package_result("package-lock.json"), package_result("services/uv.lock")]}
    result = summarize(doc, tree, tmp_path, time.time())
    assert result["unresolved_paths"] == [
        "apps/unrelated/package.json",
        "services/not-in-lock/pyproject.toml",
    ]
    assert result["status"] == "partial" and result["checked_manifests"] == 2 and result["manifests"] == 4
    (tmp_path / "package-lock.json").write_text("broken")
    (tmp_path / "services/uv.lock").write_text("not valid TOML")
    assert summarize(doc, tree, tmp_path, time.time())["unresolved"] == 4


def test_version_constraints_are_preserved_and_action_composites_are_checked(tmp_path):
    tree = make_tree(
        tmp_path,
        {
            "package-lock.json": "{}",
            ".github/actions/setup/action.yml": "runs:\n  steps:\n    - uses: example/action@v2\n",
        },
    )
    vuln = {
        "Severity": "HIGH",
        "VulnerabilityID": "CVE-2026-11111",
        "PkgName": "@scope/library",
        "InstalledVersion": "2.0.0",
        "FixedVersion": ">=2.0.1, <3.0 || >=4.0.1",
    }
    result = summarize(
        DOCUMENT | {"Results": [package_result("package-lock.json", [vuln])]}, tree, tmp_path, time.time()
    )
    assert result["findings"][0]["fixed"] == vuln["FixedVersion"]
    assert result["by_kind"] == {"workflow": 1, "dependency": 1}


def test_doctor_checks_local_availability_and_clock_without_subprocesses(monkeypatch):
    monkeypatch.setattr(security_scan, "_trivy", lambda: "/trusted/trivy")
    monkeypatch.setattr(security_scan, "database_updated", lambda: time.time() - MAX_DB_AGE - 1)
    assert "scan-db" in security_scan.scan_requirements()["scan-db"]
    monkeypatch.setattr(security_scan, "database_updated", lambda: time.time())
    assert security_scan.scan_requirements()["scan-db"].startswith("updated ")


@pytest.mark.skipif(os.getenv("OPSWATCH_TEST_TRIVY") != "1", reason="requires local Trivy and fresh DB")
async def test_real_offline_scan_of_committed_fixture(tmp_path, capsys):
    """Exercise real Git, Bubblewrap and Trivy using synthetic files and the existing local DB."""
    repo = tmp_path / "example"
    revision = make_repository(
        repo,
        {
            "app/requirements.txt": "requests==2.32.3\n",
            "Dockerfile": "FROM scratch\nUSER root\n",
            "infra/main.tf": 'resource "aws_s3_bucket" "example" { bucket = "opswatch-fixture" }\n',
            ".github/workflows/build.yml": (
                "permissions: write-all\njobs:\n  test:\n    steps:\n      - uses: example/test@v1\n"
            ),
            "notes.txt": f"Offline test fixture\n{SENSITIVE}\n",
        },
    )
    (repo / "app/requirements.txt").write_text("uncommitted>=1\n")
    args = parser().parse_args(["scan-repo", str(repo), "--json"])
    code = await scan_command(args)
    raw = capsys.readouterr().out
    assert SENSITIVE not in raw and "uncommitted" not in raw
    report = json.loads(raw)
    assert code == 1 and report["status"] == "complete", report.get("warnings", report.get("error"))
    assert report["head_sha"] == revision and report["omitted_files"] == 0
    assert report["configs"] >= 2 and report["inventory"] == [{"path": "app/requirements.txt", "packages": 1}]
    assert {"credential", "configuration", "workflow", "dependency"} <= report["by_kind"].keys()
    assert {"CI-WRITE-ALL", "CI-PIN"} <= {item["rule"] for item in report["findings"]}
    assert any(
        item.get("package") == "requests" and item.get("installed") == "2.32.3" and item.get("fixed")
        for item in report["findings"]
    )


@pytest.mark.parametrize(
    "trigger", ["pull_request_target", "[push, pull_request_target]", "{pull_request_target: {}}"]
)
def test_workflow_policy_distinguishes_structure_from_shell_and_comments(tmp_path, trigger):
    tree = make_tree(
        tmp_path,
        {
            ".github/workflows/pull.yml": (
                f"'on': {trigger}\n"
                "# permissions: read-all\n"
                "jobs:\n"
                "  test:\n"
                "    steps:\n"
                "      - run: |\n"
                "          echo 'permissions: write-all'\n"
                "          echo '${{ github.event.pull_request.title }}'\n"
                "      - 'uses': 'example/work@main'\n"
                "  safe:\n"
                "    permissions: {}\n"
                "    steps:\n"
                "      - env:\n"
                "          NAME: ${{ github.event.pull_request.title }}\n"
                '        run: echo "$NAME"\n'
            ),
            ".github/workflows/job.yml": (
                "on: push\njobs:\n  only:\n    permissions: {contents: read}\n"
                "    steps:\n      - run: echo ok\n"
            ),
            ".github/actions/local/action.yml": "runs:\n  using: composite\n  steps:\n    - uses: ./local\n",
        },
    )
    result = summarize(DOCUMENT, tree, tmp_path, time.time())
    assert result["status"] == "complete" and result["finding_count"] == 4
    assert {item["rule"]: item["line"] for item in result["findings"]} == {
        "CI-PR-TARGET": 1,
        "CI-PERMISSIONS": 1,
        "CI-EVENT-SHELL": 6,
        "CI-PIN": 9,
    }
    assert "pull_request.title" not in json.dumps(result)


@pytest.mark.parametrize("body", ["on: [", "jobs: &x [*x]", "jobs: {}\njobs: {}\n", "jobs: " + "[" * 1000])
def test_malformed_or_unsupported_workflow_reports_a_gap(tmp_path, body):
    tree = make_tree(tmp_path, {".github/workflows/test.yml": body, "private": SENSITIVE})
    result = summarize(DOCUMENT, tree, tmp_path, time.time())
    assert result["status"] == "partial"
    assert result["by_kind"] == {"credential": 1, "workflow": 1}
    assert result["findings"][-1]["rule"] == "CI-COVERAGE"


def test_multiple_credential_locations_survive_external_rules_and_chunk_boundaries(tmp_path):
    marker = "-----BEGIN " + "RSA PRIVATE KEY-----"
    data = f"{SENSITIVE}\n{'!' * 65530}{SENSITIVE} {SENSITIVE}\n\n{marker}\n"
    tree = make_tree(tmp_path, {"sample": data, "empty": ""})
    external = {
        "Class": "secret",
        "Target": "sample",
        "Secrets": [{"RuleID": "test", "Severity": "HIGH", "StartLine": 1, "Match": SENSITIVE}],
    }
    result = summarize(DOCUMENT | {"Results": [external]}, tree, tmp_path, time.time())
    assert [item["line"] for item in result["findings"]] == [1, 2, 4]
    assert result["finding_count"] == 3 and SENSITIVE not in str(result)


def test_workspace_coverage_requires_explicit_pnpm_importers_and_cargo_members(tmp_path):
    files = {
        "pnpm-lock.yaml": "lockfileVersion: '9.0'\nimporters:\n  .: {}\n  'apps/app':\n"
        "    dependencies: {}\npackages:\n  apps/other: {}\n",
        "apps/app/package.json": "{}",
        "apps/other/package.json": "{}",
        "rust/Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nexclude=["crates/hidden"]',
        "rust/Cargo.lock": '[[package]]\nname = "app"\n[[package]]\nname="library"\nsource="registry"\n',
        "rust/crates/app/Cargo.toml": '[package]\nname="app"',
        "rust/crates/hidden/Cargo.toml": '[package]\nname="app"',
        "rust/crates/library/Cargo.toml": '[package]\nname="library"',
        "rust/unrelated/Cargo.toml": '[package]\nname="app"',
    }
    tree = make_tree(tmp_path, files)
    doc = DOCUMENT | {"Results": [package_result("pnpm-lock.yaml"), package_result("rust/Cargo.lock")]}
    summary = summarize(doc, tree, tmp_path, time.time())
    assert summary["checked_manifests"] == 2
    assert summary["unresolved_paths"] == [
        "apps/other/package.json",
        "rust/crates/hidden/Cargo.toml",
        "rust/crates/library/Cargo.toml",
        "rust/unrelated/Cargo.toml",
    ]


def test_directory_targets_are_limited_to_verified_chart_and_module_roots(tmp_path):
    tree = make_tree(tmp_path, {"main.tf": "", "infra/chart/Chart.yaml": "", "docs/readme": "hello"})
    chart = {"Class": "config", "Type": "kubernetes", "Target": "/source/infra/chart"}
    module = {"Class": "config", "Type": "terraform", "Target": "/source"}
    result = summarize(DOCUMENT | {"Results": [chart, module]}, tree, tmp_path, time.time())
    assert result["configs"] == 2
    for value in ("docs", "infra", "/source/../outside", "/source/infra/./chart"):
        with pytest.raises(ValueError, match="Unknown scan target"):
            summarize(DOCUMENT | {"Results": [chart | {"Target": value}]}, tree, tmp_path, time.time())


async def test_refresh_before_scan_is_opt_in_and_only_downloads_when_needed(monkeypatch, tmp_path, capsys):
    updated = None

    async def refresh():
        nonlocal updated
        updated = time.time()
        return updated

    monkeypatch.setattr(security_scan, "database_updated", lambda: updated)
    updater = AsyncMock(side_effect=refresh)
    monkeypatch.setattr(security_scan, "update_database", updater)
    scan = AsyncMock(return_value={"status": "complete", "finding_count": 0})
    monkeypatch.setattr(security_scan, "scan_repository", scan)
    cmd = ["scan-repo", str(tmp_path), "--json"]
    assert await scan_command(parser().parse_args(cmd)) == 0
    updater.assert_not_called()
    for _ in range(2):
        assert await scan_command(parser().parse_args([*cmd, "--refresh-db"])) == 0
    updater.assert_awaited_once()
    updated = time.time() - MAX_DB_AGE - 1
    updater.side_effect = None
    assert await scan_command(parser().parse_args([*cmd, "--refresh-db"])) == 2
    assert scan.await_count == 3 and "stale" in capsys.readouterr().out


@pytest.mark.parametrize("scope", ["contents", "packages", "id-token", "security-events"])
def test_pr_write_scopes_and_global_write_grants(tmp_path, scope):
    tree = make_tree(
        tmp_path,
        {
            ".github/workflows/pull.yml": f"on: [push, pull_request]\npermissions: {{contents: read}}\n"
            f"jobs:\n  build:\n    permissions: {{{scope}: write}}\n",
            ".github/workflows/push.yml": f"on: push\npermissions: {{{scope}: write}}\n"
            "jobs:\n  release:\n    permissions: {packages: write}\n",
        },
    )
    result = summarize(DOCUMENT, tree, tmp_path, time.time())
    assert [item["rule"] for item in result["findings"]] == ["CI-WRITE", "CI-WRITE"]


def test_privileged_workflow_and_unpinned_docker_action(tmp_path):
    tree = make_tree(
        tmp_path,
        {
            ".github/workflows/downstream.yml": (
                "on:\n  workflow_run:\n    workflows: [build]\npermissions: {}\njobs:\n  test:\n    steps:\n"
                "      - uses: docker://alpine:latest\n"
                "      - uses: docker://alpine@sha256:" + "d" * 64 + "\n"
            )
        },
    )
    result = summarize(DOCUMENT, tree, tmp_path, time.time())
    assert {item["rule"]: item["line"] for item in result["findings"]} == {
        "CI-WORKFLOW-RUN": 2,
        "CI-DOCKER-PIN": 8,
    }
    assert result["finding_count"] == 2


def test_own_ci_has_no_workflow_findings():
    from opswatch.scan_workflows import workflow_findings

    root = Path(__file__).resolve().parents[1]
    assert list(workflow_findings(root, [".github/workflows/ci.yml"], str)) == []


@pytest.mark.parametrize("case", ["push", "identical", "diverged", "dirty", "missing"])
def test_ci_proves_the_revision_without_replacing_a_diverged_merge_tree(tmp_path, case):
    script = Path(__file__).resolve().parents[1] / "scripts/ci-revision.sh"
    repo = tmp_path / "repo"
    candidate = make_repository(repo, {"check": "candidate"})
    if case == "diverged":
        (repo / "check").write_text("new base")
    if case != "push":
        git(repo, "commit", "--allow-empty", "-qam", "integration")
    event = git(repo, "rev-parse", "HEAD")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    if case == "dirty":
        (repo / "scratch").write_text("untracked")
    result = subprocess.run(
        ["bash", str(script)],
        cwd=repo,
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GITHUB_ACTIONS": "true",
            "GITHUB_SHA": event,
            "CANDIDATE_SHA": "f" * 40 if case == "missing" else candidate,
        },
        text=True,
        capture_output=True,
    )
    assert git(repo, "rev-parse", "HEAD^{tree}") == tree
    if case in {"dirty", "missing"}:
        assert result.returncode != 0
        assert git(repo, "rev-parse", "HEAD") == event
    else:
        expected = event if case == "diverged" else candidate
        assert result.returncode == 0
        assert git(repo, "rev-parse", "HEAD") == expected
        assert result.stdout.startswith(f"sha={expected} dirty=false tree={tree}")
        assert f"event={event} candidate={candidate}" in result.stdout
