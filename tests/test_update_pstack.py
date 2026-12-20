import hashlib
import importlib.util
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts/update-pstack.py"
OLD, NEW = "a" * 40, "b" * 40


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("update_pstack", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def root(tmp_path):
    files = {"LICENSE": b"MIT", "skills/reflect/SKILL.md": b"old"}
    for path, data in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    (tmp_path / "sources.json").write_text(
        json.dumps(
            {
                "revision": OLD,
                "synced": "2026-01-01",
                "summaries_reviewed": OLD,
                "files": {path: hashlib.sha256(data).hexdigest() for path, data in files.items()},
            }
        )
    )
    return tmp_path


def upstream(reflect=b"new", missing=()):
    def fetch(url):
        if url.startswith("https://api.github.com/"):
            return json.dumps([{"sha": NEW}]).encode()
        assert f"/{NEW}/pstack/" in url
        path = url.split("/pstack/", 1)[1]
        if path in missing:
            raise HTTPError(url, 404, "Not Found", {}, None)
        return {"LICENSE": b"MIT", "skills/reflect/SKILL.md": reflect}[path]

    return fetch


def contents(root):
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_check_reports_drift_without_writing(script, root, capsys):
    before = contents(root)
    assert script.main(["--check"], root=root, fetch=upstream()) == 1
    assert "changed  skills/reflect/SKILL.md" in capsys.readouterr().out
    assert contents(root) == before
    assert script.main(["--check"], root=root, fetch=upstream(b"old")) == 0


def test_update_saves_changed_text_and_leaves_the_summaries_unreviewed(script, root):
    assert script.main([], root=root, fetch=upstream()) == 0
    manifest = json.loads((root / "sources.json").read_text())
    assert (root / "skills/reflect/SKILL.md").read_bytes() == b"new"
    assert manifest["files"]["skills/reflect/SKILL.md"] == hashlib.sha256(b"new").hexdigest()
    assert (manifest["revision"], manifest["summaries_reviewed"]) == (NEW, OLD)
    assert script.main(["--check"], root=root, fetch=upstream()) == 0


def test_update_without_text_changes_needs_no_new_review(script, root):
    assert script.main([], root=root, fetch=upstream(b"old")) == 0
    manifest = json.loads((root / "sources.json").read_text())
    assert manifest["revision"] == manifest["summaries_reviewed"] == NEW


def test_a_file_removed_upstream_stops_the_update_before_writing(script, root, capsys):
    before = contents(root)
    assert script.main([], root=root, fetch=upstream(missing={"LICENSE"})) == 2
    assert "Could not compare with upstream" in capsys.readouterr().err
    assert contents(root) == before
