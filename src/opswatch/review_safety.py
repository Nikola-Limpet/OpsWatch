"""Select reviewable unified-diff content locally, before any inference or persistence."""

from __future__ import annotations

import mmap
import re
from heapq import merge
from io import StringIO
from pathlib import Path
from typing import NamedTuple

from .redact import KEY_BOUNDARY as _KEY_BOUNDARY
from .redact import PROVIDER_TOKEN as _TOKEN
from .redact import SECRET_KEY, redact_diff, redact_text
from .review_batches import HUNK, MAX_DIFF_BYTES, MAX_PATCH_BYTES, diff_lines, pack_files

_PROVIDER_TOKEN = re.compile(_TOKEN.pattern.encode())
_PRIVATE_KEY = re.compile(rb"(?im)^[ \t]*-----BEGIN [A-Z0-9 -]{0,50}PRIVATE KEY-----")


def credential_lines(path: Path):
    """Read-only mapping avoids a second full copy of each blob, including minified files."""
    if not path.stat().st_size:
        return
    with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as content:
        tokens = (m for m in _PROVIDER_TOKEN.finditer(content) if m.end() - m.start() >= 20)
        line, previous, offset = 1, 0, 0
        for match in merge(_PRIVATE_KEY.finditer(content), tokens, key=lambda m: m.start()):
            while offset < match.start():
                end = min(offset + 65536, match.start())
                line += content[offset:end].count(b"\n")
                offset = end
            if line != previous:
                previous = line
                yield line


_FIELD = re.compile(r"""(?<![\w.-])([\w.-]+)["']?[ \t]*[=:][ \t]*""")
# Only a self-contained, single-line value may be hidden one line at a time.
_SCALAR = re.compile(r"""(?:"[^"\\]*"|'[^'\\]*'|[\w./+~-]+)[,;]?[ \t]*""")
_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.env[^/]*|credentials\.json|auth\.json|\.npmrc|\.netrc|\.pypirc|"
    r"\.git-credentials|\.aws/credentials|\.docker/config\.json|\.kube/config|"
    r"id_(?:rsa|ed25519|ecdsa|dsa)|[^/]+\.(?:pem|key|p12|pfx|jks))(?:/|$)"
)
_LOCATION = re.compile(r"^[\w./-]+\.\w{1,12}:\d+\b")
_FILE = re.compile(r"^diff --git ", re.MULTILINE)
_HEADER = re.compile(r"diff --git a/([^\s\"\\]+) b/([^\s\"\\]+)")
_OMITTED = "[line omitted]"
_GENERATED_LOCKS = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
    "Cargo.lock",
    "composer.lock",
    "Gemfile.lock",
    "packages.lock.json",
    "pubspec.lock",
    "gradle.lockfile",
    "Podfile.lock",
    "Package.resolved",
    "go.sum",
}
_BUNDLE = re.compile(r"\.(?:(?:min|bundle)\.(?:[cm]?js|css)|(?:[cm]?js|css)\.map)$", re.I)
_MINIFIED = re.compile(r"^[+-][^\n]{32768}", re.MULTILINE)
_OUTPUT = re.compile(r"(?:^|/)(?:dist|build|dashboard_assets/web/assets)/", re.I)
_JS_TEST = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?\Z")
_METADATA_CHANGE = re.compile(
    r"^(?:old mode |new file mode |deleted file mode |rename from |copy from )", re.M
)


def _test_path(path):
    *directories, name = path.split("/")
    if {"test", "tests", "__tests__"}.intersection(directories):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return len(name) > len("test_.py")
    return _JS_TEST.search(name) is not None


def _has_unpaired_minified_line(block):
    # Paired -/+ edits to a long line can be elided by review_batches; unpaired
    # huge additions or deletions carry no diffable context for a code reviewer.
    pending_minus = None
    for line in diff_lines(block):
        if line.startswith(("diff --git ", "--- ", "+++ ", "@@ ")):
            if pending_minus:
                return True
            pending_minus = None
            continue
        if line.removesuffix("\n") == "\\ No newline at end of file":
            continue
        is_long = len(line.removesuffix("\n")) > 32768
        if line.startswith("-"):
            if pending_minus:
                return True
            pending_minus = is_long
        elif line.startswith("+"):
            if pending_minus is None and is_long:
                return True
            pending_minus = None
        else:
            if pending_minus:
                return True
            pending_minus = None
    return bool(pending_minus)


def _generated_kind(block):
    header = _HEADER.fullmatch(block.partition("\n")[0])
    if not header:
        return None
    paths = header.groups()
    if all(path.rsplit("/", 1)[-1] in _GENERATED_LOCKS for path in paths):
        return "lock_files"
    if all(_BUNDLE.search(path) for path in paths) or (
        all(path.lower().endswith((".js", ".mjs", ".cjs", ".css")) for path in paths)
        and _MINIFIED.search(block)
        and (all(_OUTPUT.search(path) for path in paths) or _has_unpaired_minified_line(block))
    ):
        return "generated_files"
    return None


_YAML = re.compile(r"\.ya?ml(?:[.\s]|$)", re.I)
_IDENT = r"[A-Za-z_]\w*"
_TYPE = r"(?:str|bytes|int|bool|float|None)(?: *\| *None)?"
_PARAM = rf"{_IDENT}(?: *: *{_TYPE})?"
_REFERENCE = re.compile(
    rf"(?:async +)?def +{_IDENT}\( *{_PARAM}(?: *, *{_PARAM})* *\)(?: *-> *{_TYPE})? *:"
    rf"|{_IDENT} *: *{_TYPE}(?: *= *None)?"
    rf"|(?:if|elif) +{_IDENT} *[!=]= *{_IDENT} *:"
    rf"""|{_IDENT} *= *{_IDENT}\.headers\.get\((['"])(?i:authorization|cookie|x-api-key)\1\)"""
    rf"""|cookie *= *f(['"])sid=\{{{_IDENT}\}}\2"""
)


def _python_reference(line):
    # Exact shapes only. Never exempt a freely chosen literal, comment, default argument,
    # expression continuation or anything matched by a separate credential detector.
    code = line[1:].strip() if line.startswith(("+", "-", " ")) else line.partition("@@ ")[2]
    if line.startswith("@@"):
        code = code.partition("@@ ")[2].strip()
    return len(code) <= 512 and _REFERENCE.fullmatch(code) and redact_diff(line, fields=False) == line


class ReviewInput(NamedTuple):
    batches: tuple[str, ...]
    files: int
    omitted_files: int
    masked_lines: int
    flagged_files: int = 0
    generated_files: int = 0
    lock_files: int = 0
    elided: bool = False

    @property
    def limited(self):
        return bool(self.omitted_files or self.masked_lines)

    def progress(self, completed: int, corrections: int = 0):
        return {
            "batches": len(self.batches),
            "completed": completed,
            "files": self.files,
            "omitted_files": self.omitted_files,
            "masked_lines": self.masked_lines,
            **({"flagged_files": self.flagged_files} if self.flagged_files else {}),
            **({"generated_files": self.generated_files} if self.generated_files else {}),
            **({"lock_files": self.lock_files} if self.lock_files else {}),
            **({"corrections": corrections} if corrections else {}),
        }


class NoVisibleChanges(ValueError):
    """Only aggregate counts may leave preflight when every file is excluded."""

    def __init__(self, files, flagged_files, **excluded):
        super().__init__("No safe complete review is available. Inspect the changes manually.")
        self.progress = ReviewInput((), files, files, 0, flagged_files, **excluded).progress(0)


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


_JS_ENV_CONTEXT = re.compile(
    r" [ \t]*const[ \t]+[A-Z_][A-Z0-9_]*[ \t]*=[ \t]*process\.env\.[A-Z_][A-Z0-9_]*"
    r"""(?:[ \t]*(?:\|\||\?\?)[ \t]*(?:""|''))?;[ \t]*\n?"""
)
_DSN_ENV = r"[A-Za-z_][A-Za-z0-9_]*\.dsn_env"
_PY_ENV_CONTEXT = re.compile(rf" [ \t]*(?:if[ \t]+{_DSN_ENV}:|dsn[ \t]*=[ \t]*secret\({_DSN_ENV}\))[ \t]*\n?")


def _env_context(line, clean, pattern):
    # Only unchanged references without a literal value. Keep independent
    # redactions, including configured secrets and whole-file matches, in force.
    return (
        len(line) <= 512
        and pattern.fullmatch(line)
        and redact_diff(line, fields=False) == line
        and redact_diff(line) == clean
    )


def _safe_file(block):
    if _unsafe_file(block):
        return "", 0
    # Screen the WHOLE file first. Splitting anything earlier can put a credential's
    # name and value or the ends of a private key in separate reviewer prompts.
    paths = _HEADER.fullmatch(block.partition("\n")[0]).groups()
    masked = redact_diff(block, test_fixture=all(_test_path(path) for path in paths))
    if block.count("\n") != masked.count("\n"):
        return "", 0
    lines = StringIO()
    yaml_file = _YAML.search(block.partition("\n")[0])
    python_file = all(path.endswith((".py", ".pyi")) for path in paths)
    reference = None
    if python_file:
        reference = _PY_ENV_CONTEXT
    elif all(path.endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")) for path in paths):
        reference = _JS_ENV_CONTEXT
    hidden = 0
    added = visible_addition = visible_deletion = False
    for line, clean in zip(diff_lines(block), diff_lines(masked), strict=True):
        if reference and _env_context(line, clean, reference):
            lines.write(line)
            continue
        content = line.removesuffix("\n")
        change = content.startswith((" ", "+", "-")) and not content.startswith(("--- ", "+++ "))
        if change and content.startswith("+"):
            added = True
        if (line != clean or _sensitive(content)) and not (python_file and _python_reference(line)):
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
    if not added and not visible_deletion and not _METADATA_CHANGE.search(block):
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
    masked_lines = flagged_files = 0
    excluded = {"generated_files": 0, "lock_files": 0}
    for start, end in zip(starts, [*starts[1:], len(patch)], strict=True):
        block = patch[start:end]
        if allow_partial and (kind := _generated_kind(block)):
            # Full coverage stays mandatory for repair publication. Standalone
            # reviews report generated inputs separately without sending raw bytes.
            excluded[kind] += 1
            safe, hidden = "", 0
        else:
            safe, hidden = _safe_file(block)
        if not safe or hidden:
            # Only count strong indicators in additions. Never expose the file, line or value.
            flagged_files += any(
                line.startswith("+") and (_TOKEN.search(line) or _KEY_BOUNDARY.search(line))
                for line in diff_lines(block)
                if not line.startswith("+++ ")
            )
        if safe:
            included.append(safe)
            masked_lines += hidden
    omitted = len(starts) - len(included)
    if allow_partial and not included:
        raise NoVisibleChanges(omitted, flagged_files, **excluded)
    if not allow_partial and (omitted or masked_lines):
        if flagged_files:
            raise ValueError("Possible credential material in additions. Inspect privately before retrying.")
        raise ValueError("No safe complete review is available. Inspect the changes manually.")
    elided = False

    def mark_elided():
        nonlocal elided
        elided = True

    return ReviewInput(
        tuple(pack_files(included, on_elide=mark_elided)),
        len(starts),
        omitted,
        masked_lines,
        flagged_files,
        elided=elided,
        **excluded,
    )


def visible_lines(batch: str) -> dict[tuple[str, int], set[str]]:
    """Map visible changed lines to their GitHub diff sides. File metadata has no side."""
    locations: dict[tuple[str, int], set[str]] = {}
    paths = None
    old = new = None
    for line in diff_lines(batch):
        if header := _HEADER.fullmatch(line.removesuffix("\n")):
            paths = header.groups()
            old = new = None
        elif not paths:
            continue
        elif match := HUNK.match(line):
            old, new = int(match[1]), int(match[3])
        elif old is None:
            if line.startswith(("old mode ", "new file mode ", "deleted file mode ", "rename ", "copy ")):
                locations.setdefault((paths[1], 0), set())
        elif line.startswith(" "):
            old += 1
            new += 1
        elif line.startswith(("+", "-")):
            if line[1:].removesuffix("\n") != _OMITTED:
                if line[0] == "+":
                    locations.setdefault((paths[1], new), set()).add("RIGHT")
                else:
                    sides = locations.setdefault((paths[0], old), set())
                    # GitHub addresses a renamed file by its new path, so an old line
                    # under the old path stays reviewable but cannot hold a comment.
                    if paths[0] == paths[1]:
                        sides.add("LEFT")
            old += line[0] == "-"
            new += line[0] == "+"
    return locations


def visible_locations(batch: str) -> set[tuple[str, int]]:
    """Accept references only to visible changed lines or file-level metadata in this batch."""
    return set(visible_lines(batch))
