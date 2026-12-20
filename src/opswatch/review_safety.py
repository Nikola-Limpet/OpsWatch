"""Select reviewable unified-diff content locally, before any inference or persistence."""

from __future__ import annotations

import re
import sys
from typing import NamedTuple

from .redact import SECRET_KEY, redact_text

MAX_PATCH_BYTES = 128 * 1024
_KEY_BOUNDARY = re.compile(r"-----(?:BEGIN|END) [^\r\n]*PRIVATE KEY-----", re.I)
_TOKEN = re.compile(
    r"(?i)(?:gh[oprsu]_|github_pat_|(?<!\w)sk-|xox[baprs]-|glpat-|sk_live_|rk_live_)"
    r"[\w-]{6,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{30,}"
)
_FIELD = re.compile(r"""(?<![\w.-])([\w.-]+)["']?[ \t]*(?:=|:)[ \t]*""")
# Only a self-contained, single-line value may be hidden one line at a time.
_SCALAR = re.compile(r"""(?:"[^"\\]*"|'[^'\\]*'|[\w./+~-]+)[,;]?[ \t]*""")
_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.env[^/]*|credentials\.json|auth\.json|\.npmrc|\.netrc|\.pypirc|"
    r"\.git-credentials|id_(?:rsa|ed25519|ecdsa|dsa)|[^/]+\.(?:pem|key|p12|pfx|jks))(?:/|$)"
)
_LOCATION = re.compile(r"^[\w./-]+\.\w{1,12}:\d+\b")
_FILE = re.compile(r"^diff --git ", re.MULTILINE)
_HEADER = re.compile(r"diff --git a/([^\s\"\\]+) b/([^\s\"\\]+)")
_OMITTED = "[line omitted]"


class ReviewInput(NamedTuple):
    text: str
    limited: bool


def _sensitive_fields(text):
    for field in _FIELD.finditer(text):
        if SECRET_KEY.search(field[1]):
            yield field


def _sensitive(text):
    return bool(_TOKEN.search(text) or _KEY_BOUNDARY.search(text) or next(_sensitive_fields(text), None))


def safe_report_text(text: str, limit: int) -> str:
    """Filter the entire generated field before shortening it for storage or publication."""
    if _sensitive(text) or redact_text(text, len(text) + 1) != text:
        location = _LOCATION.match(text)
        if location and not _sensitive(location[0]) and redact_text(location[0]) == location[0]:
            return (location[0] + " [redacted]")[:limit]
        return "[redacted]"
    return text[:limit]


def _unsafe_file(block):
    if len(block.encode()) > MAX_PATCH_BYTES or "\ufffd" in block or "\x00" in block:
        return True
    header = _HEADER.fullmatch(block.partition("\n")[0])
    if not header or any(_PATH.search(path) for path in header.groups()):
        return True
    if _KEY_BOUNDARY.search(block) or re.search(r"^(?:Binary files |GIT binary patch)", block, re.M):
        return True
    # Check both sides of a rename. Never try to decode ambiguous Git path quoting.
    for path in re.findall(r"^(?:---|\+\+\+) (.+)$", block, re.M):
        if path.startswith('"') or _PATH.search(path.strip()):
            return True
    return False


def _visible_changes(lines):
    # If the only new lines are hidden, do not present the removed code as a deletion.
    additions = [line for line in lines if line.startswith("+") and not line.startswith("+++ ")]
    changes = additions or [line for line in lines if line.startswith("-") and not line.startswith("--- ")]
    return any(line[1:].strip() not in {"", _OMITTED} for line in changes)


def _safe_file(block):
    if _unsafe_file(block):
        return ""
    # Compare with the full existing redactor to catch environment secrets, userinfo,
    # email addresses and encoded parameters. A change across lines hides the file.
    lines = block.split("\n")
    masked = redact_text(block, sys.maxsize).split("\n")
    if len(lines) != len(masked):
        return ""
    for index, (line, clean) in enumerate(zip(lines, masked, strict=True)):
        if line == clean and not _sensitive(line):
            continue
        if not line.startswith((" ", "+", "-")) or line.startswith(("--- ", "+++ ")):
            return ""
        if any(not _SCALAR.fullmatch(line, field.end()) for field in _sensitive_fields(line)):
            return ""
        lines[index] = line[0] + _OMITTED
    return "\n".join(lines) if _visible_changes(lines) else ""


def _priority(block):
    path = block.partition("\n")[0].casefold()
    if "/tests/" in path or ".test." in path or path.endswith((".md", ".lock")):
        return 2
    if "/dashboard_assets/" in path or path.endswith((".min.js", ".min.css", "package-lock.json")):
        return 3
    return 1


def prepare_review(patch: str, *, allow_partial: bool) -> ReviewInput:
    """Keep whole files within the prompt budget. Repairs require complete coverage."""
    if not patch.startswith("diff --git "):
        raise ValueError("Review requires a nonempty unified diff")
    starts = [match.start() for match in _FILE.finditer(patch)]
    blocks = [patch[start:end] for start, end in zip(starts, [*starts[1:], len(patch)], strict=True)]
    remaining = MAX_PATCH_BYTES
    included = {}
    limited = False
    for index in sorted(range(len(blocks)), key=lambda i: _priority(blocks[i])):
        block = blocks[index]
        safe = _safe_file(block)
        size = len(safe.encode())
        if not safe or size > remaining:
            limited = True
            continue
        included[index] = safe
        limited |= safe != block
        remaining -= size
    if not included or (limited and not allow_partial):
        raise ValueError("No safe complete review is available. Inspect the changes manually.")
    return ReviewInput("".join(included[i] for i in sorted(included)), limited)
