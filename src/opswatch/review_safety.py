"""Select reviewable unified-diff content locally, before any inference or persistence."""

from __future__ import annotations

import re
import sys
from io import StringIO
from typing import NamedTuple

from .redact import SECRET_KEY, redact_text
from .review_batches import MAX_DIFF_BYTES, MAX_PATCH_BYTES, diff_lines, pack_files

_KEY_BOUNDARY = re.compile(r"-----(?:BEGIN|END) [^\r\n]*PRIVATE KEY-----", re.I)
_TOKEN = re.compile(
    r"(?i)(?:gh[oprsu]_|github_pat_|(?<!\w)sk-|xox[baprs]-|glpat-|sk_live_|rk_live_)"
    r"[\w-]{6,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{30,}"
)
_FIELD = re.compile(r"""(?<![\w.-])([\w.-]+)["']?[ \t]*[=:][ \t]*""")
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
_YAML = re.compile(r"\.ya?ml(?:[.\s]|$)", re.I)


class ReviewInput(NamedTuple):
    batches: tuple[str, ...]
    files: int
    omitted_files: int
    masked_lines: int

    @property
    def limited(self):
        return bool(self.omitted_files or self.masked_lines)

    def progress(self, completed: int):
        return {
            "batches": len(self.batches),
            "completed": completed,
            "files": self.files,
            "omitted_files": self.omitted_files,
            "masked_lines": self.masked_lines,
        }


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
    if "\ufffd" in block or "\x00" in block:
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


def _ambiguous_value(content, yaml_file):
    for field in _sensitive_fields(content):
        if not _SCALAR.fullmatch(content, field.end()):
            return True
        # In YAML even a plain scalar can continue on later indented lines,
        # including a context line on just one side of a replacement.
        if yaml_file and ":" in field[0] and content[field.end()] not in "\"'":
            return True
    return False


def _safe_file(block):
    if _unsafe_file(block):
        return "", 0
    # Screen the WHOLE file first. Splitting anything earlier can put a credential's
    # name and value or the ends of a private key in separate reviewer prompts.
    masked = redact_text(block, sys.maxsize)
    if block.count("\n") != masked.count("\n"):
        return "", 0
    lines = StringIO()
    yaml_file = _YAML.search(block.partition("\n")[0])
    hidden = 0
    added = visible_addition = visible_deletion = False
    for line, clean in zip(diff_lines(block), diff_lines(masked), strict=True):
        content = line.removesuffix("\n")
        change = content.startswith((" ", "+", "-")) and not content.startswith(("--- ", "+++ "))
        if change and content.startswith("+"):
            added = True
        if line != clean or _sensitive(content):
            if not change or _ambiguous_value(content, yaml_file):
                return "", 0
            lines.write(content[0] + _OMITTED + ("\n" if line.endswith("\n") else ""))
            hidden += 1
        else:
            lines.write(line)
            if change and content[1:].strip():
                visible_addition |= content[0] == "+"
                visible_deletion |= content[0] == "-"
    # Do not misrepresent a hidden replacement as a deletion.
    if hidden and not (visible_addition if added else visible_deletion):
        return "", 0
    if (
        not added
        and not visible_deletion
        and not re.search(
            r"^(?:old mode |new file mode |deleted file mode |rename from |copy from )", block, re.M
        )
    ):
        return "", 0
    return lines.getvalue(), hidden


def prepare_review(patch: str, *, allow_partial: bool) -> ReviewInput:
    """Filter locally, then batch eligible PR changes. Repair publication stays single-pass."""
    if not patch.startswith("diff --git "):
        raise ValueError("Review requires a nonempty unified diff")
    size = len(patch.encode())
    if size > MAX_DIFF_BYTES:
        raise ValueError("The PR diff exceeds the 32 MiB local review limit. Inspect it manually.")
    if not allow_partial and size > MAX_PATCH_BYTES:
        raise ValueError("This repair exceeds the single-review limit. Inspect the changes manually.")
    starts = [match.start() for match in _FILE.finditer(patch)]
    included = []
    masked_lines = 0
    for start, end in zip(starts, [*starts[1:], len(patch)], strict=True):
        safe, hidden = _safe_file(patch[start:end])
        if safe:
            included.append(safe)
            masked_lines += hidden
    omitted = len(starts) - len(included)
    if not included or (not allow_partial and (omitted or masked_lines)):
        raise ValueError("No safe complete review is available. Inspect the changes manually.")
    return ReviewInput(tuple(pack_files(included)), len(starts), omitted, masked_lines)
