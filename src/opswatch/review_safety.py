"""Select reviewable unified-diff content locally, before any inference or persistence."""

from __future__ import annotations

import ast
import mmap
import re
import warnings
from heapq import merge
from io import StringIO
from pathlib import Path
from typing import NamedTuple

from .redact import _DATABASE_URL, _JWT, SECRET_KEY, diff_redactor, redact_text
from .redact import KEY_BOUNDARY as _KEY_BOUNDARY
from .redact import PROVIDER_TOKEN as _TOKEN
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


_FIELD = re.compile(r"""(?<![\w.-])([\w.-]+)(?:["'](?:[ \t]*\])?)?\??[ \t]*[=:][ \t]*""")
# Only a self-contained, single-line value may be hidden one line at a time.
_SCALAR = re.compile(r"""(?:"[^"\\]*"|'[^'\\]*'|[\w./+~-]+)[,;]?[ \t]*""")
_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.env[^/]*|credentials\.json|auth\.json|\.npmrc|\.netrc|\.pypirc|"
    r"\.git-credentials|\.aws/credentials|\.docker/config\.json|\.kube/config|"
    r"id_(?:rsa|ed25519|ecdsa|dsa)|[^/]+\.(?:pem|key|p12|pfx|jks))(?:/|$)"
)
_LOCATION = re.compile(r"^[\w./-]+\.\w{1,12}:\d+\b")
_FILE = re.compile(r"^diff --git ", re.MULTILINE)
_BINARY = re.compile(r"^(?:Binary files |GIT binary patch)", re.M)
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


def _excluded_kind(block):
    if _BINARY.search(block):
        return "binary_files"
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
_PY_NAME = r"(?:str|bytes|int|bool|float|list|dict|tuple|(?:[a-z_]\w*\.)*[A-Z]\w*)"
_PY_TYPE = rf"{_PY_NAME}(?:\[{_PY_NAME}(?: *, *{_PY_NAME})*\])?"
_TYPE = rf"{_PY_TYPE}(?: *\| *{_PY_TYPE})*"
_PARAM = rf"{_IDENT}(?: *: *{_TYPE})?(?: *= *None)?"
_ATTR = rf"{_IDENT}(?:\.{_IDENT})*"
_TEST = rf"(?:not +)?{_ATTR}"
_REFERENCE = re.compile(
    rf"(?:async +)?def +{_IDENT}\( *{_PARAM}(?: *, *{_PARAM})* *\)(?: *-> *{_TYPE})? *:"
    rf"|{_IDENT} *: *{_TYPE}(?: *= *None)?,?"
    rf"|(?:async +)?def +{_IDENT}\( *{_PARAM}(?: *, *{_PARAM})* *,"
    rf"|(?:if|elif) +{_IDENT} *[!=]= *{_IDENT} *:"
    rf"|(?:if|elif) +{_TEST}(?: +(?:and|or) +{_TEST})+ *:"
    rf"""|(?:if|elif) +{_IDENT}\[(?:'kind'|"kind")\] *[!=]= *(?:'credentials?'|"credentials?") *:"""
    rf"|{_IDENT} *= *{_ATTR} +if +{_TEST} +else +{_ATTR}"
    rf"""|{_IDENT} *= *{_IDENT}\.headers\.get\((['"])(?i:authorization|cookie|x-api-key)\1\)"""
    rf"""|cookie *= *f(['"])sid=\{{{_IDENT}\}}\2"""
)


_JS_NAME = r"(?:string|number|boolean|unknown|void|null|undefined|[A-Z]\w*)"
_JS_UNION = rf"{_JS_NAME}(?: *\| *{_JS_NAME}){{0,7}}"
_JS_ATOM = rf"{_JS_NAME}(?:< *{_JS_UNION}(?: *, *{_JS_UNION}){{0,3}} *>)?(?:\[\])?"
_JS_TYPE = rf"{_JS_ATOM}(?: *\| *{_JS_ATOM}){{0,7}}"
_JS_FIELD = rf"{_IDENT}\?? *: *{_JS_TYPE}"
_JS_PARAMS = rf"{_JS_FIELD}(?: *, *{_JS_FIELD})*"
_JS_REFERENCE = re.compile(
    rf"(?:export +)?(?:async +)?function +{_IDENT}\( *{_JS_PARAMS} *\)(?: *: *{_JS_TYPE})? *[{{;]"
    rf"|(?:export +)?(?:const|let) +{_IDENT} *= *(?:async +)?\( *{_JS_PARAMS} *\) *=> *\{{"
    rf"|(?:export +)?(?:interface +{_IDENT}|type +{_IDENT} *=) *\{{ *"
    rf"{_JS_FIELD}(?: *[;,] *{_JS_FIELD})* *[;,]? *\}};?"
    rf"|(?:readonly +)?{_JS_FIELD}[;,]?"
    rf"|(?:(?:const|let|var) +)?{_IDENT}(?: *: *{_JS_TYPE})? *= *(?:{_IDENT}\.)?headers"
    r"""(?:\.get\((['"])(?i:authorization|cookie|x-api-key)\1\)|"""
    r"""\[(['"])(?i:authorization|cookie|x-api-key)\2\]|\.authorization);?"""
)


def _code_reference(line, pattern, redact_diff):
    # Exact shapes only. Never exempt a freely chosen literal, comment, non-null default,
    # expression continuation or anything matched by a separate credential detector.
    code = line[1:].strip() if line.startswith(("+", "-", " ")) else line.partition("@@ ")[2]
    if line.startswith("@@"):
        code = code.partition("@@ ")[2].strip()
        # Git truncates optional function context. An arrow directly after a complete
        # signature contributes no value and is never accepted on an actual source line.
        if pattern is _REFERENCE and code.endswith("->"):
            code = code[:-2].rstrip() + ":"
    return len(code) <= 512 and pattern.fullmatch(code) and redact_diff(line, fields=False) == line


class ReviewInput(NamedTuple):
    batches: tuple[str, ...]
    files: int
    omitted_files: int
    masked_lines: int
    flagged_files: int = 0
    generated_files: int = 0
    lock_files: int = 0
    binary_files: int = 0
    elided: bool = False

    @property
    def limited(self):
        return bool(self.omitted_files or self.masked_lines)

    def progress(self, completed: int, corrections: int = 0):
        filtered = self.omitted_files - self.generated_files - self.lock_files - self.binary_files
        return {
            "batches": len(self.batches),
            "completed": completed,
            "files": self.files,
            "omitted_files": self.omitted_files,
            "masked_lines": self.masked_lines,
            **({"flagged_files": self.flagged_files} if self.flagged_files else {}),
            **({"generated_files": self.generated_files} if self.generated_files else {}),
            **({"lock_files": self.lock_files} if self.lock_files else {}),
            **({"binary_files": self.binary_files} if self.binary_files else {}),
            **({"filtered_files": filtered} if filtered else {}),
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
    if _KEY_BOUNDARY.search(block) or _BINARY.search(block):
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


_JS_LITERAL = r"""(?:"[^"\\\r\n]*"|'[^'\\\r\n]*'|\d{1,9})"""
_JS_COUNT = rf"{_IDENT} *: *\d{{1,9}}"
_JS_CLOSED = re.compile(
    rf"{_IDENT} *: *(?:\[ *{_JS_LITERAL}(?: *, *{_JS_LITERAL})* *\]"
    rf"|\{{ *{_JS_COUNT}(?: *, *{_JS_COUNT})* *\}}) *,?"
    rf"|(?:(?:const|let) +)?{_IDENT} *= *{_IDENT}\.{_IDENT}\( *{_JS_LITERAL} *\) *;"
    rf"|const +{_IDENT} *= *\d{{1,5}}(?: *\* *\d{{1,5}}){{1,5}};"
)
# Parsing an isolated line cannot prove that a surrounding expression ended.
# Guard adjacent Python strings, operators, calls, indexing and JS/TS chaining.
_CONTINUATION = re.compile(
    r"""[+.(\[|%*/@&^<>!=?:~`\\-]|"""
    r"(?:and|or|in|is|not|as|satisfies|instanceof)\b",
    re.I,
)
_NEXT_LITERAL = re.compile(r"""[rubft]{0,2}['"]""", re.I)
_MAPPING_KEY = re.compile(r"""(?:"[\w.-]+"|'[\w.-]+')\s*:""")
_PYTHON_SOURCE = (".py", ".pyi")
_JS_SOURCE = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")


def _continues_value(code, *, literal):
    if _NEXT_LITERAL.match(code):
        # A quoted mapping key cannot extend a closed call or collection.
        # A preceding string can itself be part of that key.
        return literal or not _MAPPING_KEY.match(code)
    if code.startswith(("if ", "else ", "for ")) and not code.rstrip().endswith(":"):
        return True
    return bool(_CONTINUATION.match(code))


def _closed_source_line(content, *, python, js):
    """Is it safe to hide the whole line instead of the file? Never reveal a value here."""
    if len(content) > 512 or not (python or js):
        return False
    code = content[1:].strip()
    if js:
        return bool(_JS_CLOSED.fullmatch(code))
    return _closed_python_statement(code)


def _closed_python_statement(code):
    # Only structurally complete statements or delimited list, dict or call entries.
    # No open-ended string, implicit literal concatenation, comment or line continuation.
    if any(x in code for x in ('"""', "'''", "\r")):
        return False
    if not code.startswith("assert ") and not code.endswith((")", "]", "}", ",", "'", '"')):
        return False
    if code.startswith("else {"):
        code = code[5:]
    if code.endswith(",") and code.startswith(("'", '"')):
        code = "{" + code + "}"
    with warnings.catch_warnings():
        # Parser diagnostics may quote the source. Do not print any portion of the line.
        warnings.simplefilter("ignore")
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return False
    if len(tree.body) != 1:
        return False
    statement = tree.body[0]
    if statement.end_col_offset != len(code.encode()):
        return False  # e.g. a trailing comment with a second assignment
    if isinstance(statement, ast.Assert):
        return True
    if code.endswith(("'", '"')):
        # A plain key= or bare string inside a container could silently concatenate
        # a following literal. An attribute assignment must be a standalone statement.
        return isinstance(statement, ast.Assign) and isinstance(
            statement.targets[0], (ast.Attribute, ast.Subscript)
        )
    return isinstance(statement, (ast.Assign, ast.Expr, ast.Return))


_JS_ENV_CONTEXT = re.compile(
    r" [ \t]*const[ \t]+[A-Z_][A-Z0-9_]*[ \t]*=[ \t]*process\.env\.[A-Z_][A-Z0-9_]*"
    r"""(?:[ \t]*(?:\|\||\?\?)[ \t]*(?:""|''))?;[ \t]*\n?"""
)
_DSN_ENV = r"[A-Za-z_][A-Za-z0-9_]*\.dsn_env"
_PY_ENV_CONTEXT = re.compile(rf" [ \t]*(?:if[ \t]+{_DSN_ENV}:|dsn[ \t]*=[ \t]*secret\({_DSN_ENV}\))[ \t]*\n?")


def _env_context(line, clean, pattern, redact_diff):
    # Only unchanged references without a literal value. Keep independent
    # redactions, including configured secrets and whole-file matches, in force.
    return (
        len(line) <= 512
        and pattern.fullmatch(line)
        and redact_diff(line, fields=False) == line
        and redact_diff(line) == clean
    )


class _FileScreen:
    """Keep reference and continuation state scoped to one already-redacted diff."""

    def __init__(self, header, paths, redact_diff):
        self.redact_diff = redact_diff
        self.yaml = bool(_YAML.search(header))
        self.python = all(path.endswith(_PYTHON_SOURCE) for path in paths)
        self.js = all(path.endswith(_JS_SOURCE) for path in paths)
        self.source = any(path.endswith(_PYTHON_SOURCE + _JS_SOURCE) for path in paths)
        self.context = self.reference = None
        if self.python:
            self.context, self.reference = _PY_ENV_CONTEXT, _REFERENCE
        elif self.js:
            self.context, self.reference = _JS_ENV_CONTEXT, _JS_REFERENCE
        self.hidden = 0
        self.pending_expression: dict[str, bool] = {}
        self.previous_reference = False
        self.added = False
        self.visible = set()

    def _continues_expression(self, content):
        # Comments and blank lines do not close the expression. Never use an
        # addition to clear a pending deletion, or vice versa.
        next_code = content[1:].lstrip()
        if (
            not next_code
            or (self.python and next_code.startswith("#"))
            or (self.js and next_code.startswith("//"))
        ):
            return False
        sides = "+-" if content[0] == " " else content[0]
        for side in sides:
            literal = self.pending_expression.pop(side, None)
            if literal is not None and _continues_value(next_code, literal=literal):
                return True
        return False

    def _mask(self, line, content):
        if self.source and not (self.python or self.js):
            # A cross-language rename has no single set of comment and continuation rules.
            return None
        if _ambiguous_value(content, self.yaml) and not _closed_source_line(
            content, python=self.python, js=self.js
        ):
            return None
        self.hidden += 1
        code = content.rstrip()
        # A generic email or URL redaction need not be a source expression.
        # Track all credential fields, plus hidden literals, calls and indices.
        literal = code.endswith(("'", '"', "`"))
        if (
            self.source
            and not code.endswith((",", ";"))
            and (literal or code.endswith((")", "]")) or _sensitive(content))
        ):
            for side in "+-" if content[0] == " " else content[0]:
                self.pending_expression[side] = literal
        return content[0] + _OMITTED + ("\n" if line.endswith("\n") else "")

    def _sensitive_value(self, line, clean, content):
        if line == clean and not _sensitive(content):
            return False
        if self.reference and _code_reference(line, self.reference, self.redact_diff):
            self.previous_reference = True
            return False
        return True

    def screen(self, line: str, clean: str) -> str | None:
        """Return a safe line or None when the entire file must be withheld."""
        if self.previous_reference and line.startswith(("+", "-")) and clean == '"[redacted]"' + line[1:]:
            # The generic quoted-field detector consumed only Git's marker after a
            # verified comparison ending in a colon. Screen the following line again.
            clean = self.redact_diff(line)
        self.previous_reference = False
        if self.context and _env_context(line, clean, self.context, self.redact_diff):
            return line
        content = line.removesuffix("\n")
        change = content.startswith((" ", "+", "-")) and not content.startswith(("--- ", "+++ "))
        if self.pending_expression and change and self._continues_expression(content):
            return None
        if change and content.startswith("+"):
            self.added = True
        if self._sensitive_value(line, clean, content):
            return self._mask(line, content) if change else None
        if change and content[1:].strip():
            self.visible.add(content[0])
        return line

    def reviewable(self, block):
        # Do not misrepresent a hidden replacement as a deletion.
        required = "+" if self.added else "-"
        if self.hidden and required not in self.visible:
            return False
        return self.added or "-" in self.visible or bool(_METADATA_CHANGE.search(block))


def _safe_file(block, redact_diff):
    if _unsafe_file(block):
        return "", 0
    # Screen the WHOLE file first. Splitting anything earlier can put a credential's
    # name and value or the ends of a private key in separate reviewer prompts.
    header = block.partition("\n")[0]
    paths = _HEADER.fullmatch(header).groups()
    masked = redact_diff(block, test_fixture=all(_test_path(path) for path in paths))
    if block.count("\n") != masked.count("\n"):
        return "", 0
    screen = _FileScreen(header, paths, redact_diff)
    lines = StringIO()
    for line, clean in zip(diff_lines(block), diff_lines(masked), strict=True):
        safe = screen.screen(line, clean)
        if safe is None:
            return "", 0
        lines.write(safe)
    if not screen.reviewable(block):
        return "", 0
    return lines.getvalue(), screen.hidden


def _credential_indicator(line):
    if _TOKEN.search(line) or _KEY_BOUNDARY.search(line) or _JWT.search(line):
        return True
    for match in _DATABASE_URL.finditer(line):
        authority = match[0].partition("://")[2].partition("/")[0]
        if "@" in authority or re.search(r"(?i)[?&](?:password|passwd|token)=", match[0]):
            return True
    return False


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
    excluded = {"generated_files": 0, "lock_files": 0, "binary_files": 0}
    redact_diff = diff_redactor()
    for start, end in zip(starts, [*starts[1:], len(patch)], strict=True):
        block = patch[start:end]
        if allow_partial and (kind := _excluded_kind(block)):
            # Full coverage stays mandatory for repair publication. Standalone
            # reviews report generated inputs separately without sending raw bytes.
            excluded[kind] += 1
            safe, hidden = "", 0
        else:
            safe, hidden = _safe_file(block, redact_diff)
        if not safe or hidden:
            # Only count strong indicators in additions. Never expose the file, line or value.
            flagged_files += any(
                line.startswith("+") and _credential_indicator(line)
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
