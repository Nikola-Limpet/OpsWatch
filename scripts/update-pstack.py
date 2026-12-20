#!/usr/bin/env python3
"""Compare the vendored pstack guidance with upstream, or save the upstream text for review.

python3 scripts/update-pstack.py --check   List changed files. Writes nothing. Exits 1 when outdated.
python3 scripts/update-pstack.py           Save the changed files and the new pin.

This text becomes part of agent prompts, so an update always needs a person to read it.
After saving, read the Git diff, revise the step summaries in src/opswatch/pstack.py, then set
"summaries_reviewed" in sources.json to the new revision. The tests fail until you do.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1] / "src/opswatch/workflow_sources/pstack"
API = "https://api.github.com/repos/cursor/plugins/commits?path=pstack&per_page=1"
RAW = "https://raw.githubusercontent.com/cursor/plugins"
MAX_BYTES = 256 * 1024


def download(url: str) -> bytes:
    with urlopen(url, timeout=20) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{url} is larger than {MAX_BYTES} bytes")
    return data


def compare(root: Path, fetch=download) -> tuple[dict, str, dict[str, bytes]]:
    """Return the saved manifest, the latest revision and the documents that changed."""
    manifest = json.loads((root / "sources.json").read_text(encoding="utf-8"))
    revision = json.loads(fetch(API))[0]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("GitHub returned an invalid revision")
    paths = list(manifest["files"])
    with ThreadPoolExecutor(8) as pool:
        documents = dict(
            zip(paths, pool.map(lambda path: fetch(f"{RAW}/{revision}/pstack/{path}"), paths), strict=True)
        )
    changed = {
        path: data
        for path, data in documents.items()
        if hashlib.sha256(data).hexdigest() != manifest["files"][path]
    }
    return manifest, revision, changed


def save(root: Path, manifest: dict, revision: str, changed: dict[str, bytes], today: str) -> None:
    """Write the manifest last, so an interrupted update is repeated by the next run."""
    for path, data in changed.items():
        (root / path).write_bytes(data)
        manifest["files"][path] = hashlib.sha256(data).hexdigest()
    if not changed and manifest["summaries_reviewed"] == manifest["revision"]:
        manifest["summaries_reviewed"] = revision
    manifest.update(revision=revision, synced=today)
    (root / "sources.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def main(argv=None, *, root: Path = ROOT, fetch=download) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--check", action="store_true", help="report changes without writing files")
    options = parser.parse_args(argv)
    try:
        manifest, revision, changed = compare(root, fetch)
    except (URLError, TimeoutError, ValueError, KeyError, IndexError) as error:
        # A missing file means upstream moved or removed it. Nothing has been written yet.
        print(f"Could not compare with upstream: {error}", file=sys.stderr)
        return 2
    print(f"Pinned {manifest['revision'][:10]}, synced {manifest['synced']}. Upstream {revision[:10]}.")
    for path in sorted(changed):
        print(f"  changed  {path}")
    if options.check:
        print("Run without --check to save these changes for review." if changed else "Guidance is current.")
        return int(bool(changed))
    save(root, manifest, revision, changed, datetime.now(UTC).date().isoformat())
    print(
        "Saved. Read the Git diff, revise the summaries in src/opswatch/pstack.py, then set\n"
        f'"summaries_reviewed" to "{revision}" in sources.json.'
        if changed
        else "No text changed. Recorded the new sync date."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
