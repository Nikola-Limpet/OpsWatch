from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import Any
from urllib.parse import unquote_plus

SECRET_KEY = re.compile(
    r"password|passwd|passphrase|secret|(?:api|access|private|signing|session|auth)[_-]?key|"
    r"token|authorization|cookie|dsn|connection.?string|credentials?|signature|"
    r"database[_-]?url|(?:^|[._-])(?:auth|pwd|jwt|csrf|xsrf)$",
    re.I,
)
PROVIDER_TOKEN = re.compile(
    r"(?i)(?:gh[oprsu]_|github_pat_|(?<!\w)sk-|xox[baprs]-|glpat-|sk_live_|rk_live_)"
    r"[\w-]{6,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{30,}"
)
KEY_BOUNDARY = re.compile(r"-----(BEGIN|END) [^\r\n]*?PRIVATE KEY-----", re.I)
_CONFIGURED_NAMES: set[str] = set()
_HEADER_NAMES: set[str] = set()


def register_private_names(names, headers):
    """Remember configuration references, never the environment values themselves."""
    _CONFIGURED_NAMES.update(name for name in names if name)
    _HEADER_NAMES.update(name for name in headers if name)


def _redact_keys(text):
    # A log fragment may contain only one boundary. Hide the open end as well.
    start = 0
    inside = False
    parts = []
    for marker in KEY_BOUNDARY.finditer(text):
        if marker[1].upper() == "BEGIN":
            if not inside:
                parts.extend((text[start : marker.start()], "[redacted]"))
            inside = True
        else:
            if not inside:
                parts.append("[redacted]")
            inside = False
        start = marker.end()
    if not inside:
        parts.append(text[start:])
    return "".join(parts)


# Short query names such as "key" and "session" also identify ordinary OpsWatch records.
_QUERY_KEY = re.compile(r"key|code|sig|session(?:[_-]?id)?|auth[_-]?code|code[_-]?verifier")
_USERINFO = re.compile(r"""(://)[^/?#\s"'<>]+@""")
_FIELD = re.compile(
    r"""[?&#](?P<param>[^?&#=\s"'<>]+)=|"""
    r"""(?P<quote>["'])(?P<quoted>[^"'\\\r\n]+)(?P=quote)(?:[ \t]*\])?\s*[:=]\s*|"""
    r"(?<![\w.-])(?P<bare>[\w.-]+)[ \t]*[:=][ \t]*"
)
_QUERY_VALUE = re.compile(r"""(["'])[^&#"'\r\n]*\1(?=[&#\s]|$)|[^&#\s"'<>]+""")
_SCALAR = re.compile(r"""(?:(?:bearer|basic|token|api[_-]?key)[ \t]+)?[^\s,;"'\[\]{}]+""", re.I)
# Possessive repetitions avoid retaining a backtracking point for every character of a long value.
_QUOTED_VALUE = re.compile(r"""(?:"(?:\\.|[^"\\])*+"?|'(?:\\.|[^'\\])*+'?)""")
_VALUE = re.compile(r"""(?:(?:bearer|basic)[ \t]+)?(?:[^\s,;"'&]|&(?![\w.-]+=))++""", re.I)
# Keep surrounding log fields for simple schemes. Multi-part schemes can use the entire line.
_SIMPLE_AUTH = re.compile(r"""(?:bearer|basic|token|api[_-]?key)[ \t]+(?![\w.-]+=[^=\s])[^\s,;"'<>]+""", re.I)
_MASKED = re.compile(r"\[redacted\]")
_HEADER = re.compile(r"[^\r\n]+")
_DATABASE_URL = re.compile(r"""(?i)(?:postgres(?:ql)?|mysql|rediss?)://[^\s"'<>]+""")
_AUTHORIZATION = re.compile(r"(?i)\b(?:bearer|basic)[ \t]+[a-z0-9+/_.=~:\-]+")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b")
# In a diff, the leading + or - alone cannot be the local part of an address.
# Keep matching actual addresses elsewhere on the same line, including in decorator arguments.
_DIFF_EMAIL = re.compile(r"(?!^[+-]@)" + _EMAIL.pattern, re.MULTILINE)
# Limit the exception to quoted fixture constants in test diffs. Other detectors
# still apply, including registered environment values and URL user information.
_FIXTURE_EMAIL = re.compile(
    r"""(?!(?<=["'])(?:alice|bob|user|test|admin)@(?:example\.invalid|test\.example)(?=["']))"""
    + _DIFF_EMAIL.pattern,
    re.MULTILINE,
)
_JWT = re.compile(r"(?<![\w-])eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b")


def _field_value(text: str, field: re.Match, name: str) -> tuple[re.Match | None, str]:
    start = field.end()
    quote = field["quote"] or ""
    if field["param"]:
        return _QUERY_VALUE.match(text, start), ""
    if text.startswith(("'", '"'), start):
        return _QUOTED_VALUE.match(text, start), text[start]
    if name.endswith(("authorization", "auth")):
        value = _MASKED.match(text, start) or _SIMPLE_AUTH.match(text, start) or _HEADER.match(text, start)
        return value, quote
    if name.endswith("cookie") and field[0].rstrip().endswith(":"):
        return _HEADER.match(text, start), quote
    return (_SCALAR if quote else _VALUE).match(text, start), quote


def _redact_fields(text: str) -> str:
    # Scan names once. Only consume sensitive values, since a message can itself contain fields.
    if "=" not in text and ":" not in text:
        return text
    parts = []
    end = 0
    for field in _FIELD.finditer(text):
        if field.start() < end:
            continue
        param = field["param"]
        name = (unquote_plus(param) if param else field["quoted"] or field["bare"]).casefold()
        if not SECRET_KEY.search(name) and not (param and _QUERY_KEY.fullmatch(name)):
            continue
        value, quote = _field_value(text, field, name)
        if value:
            parts.extend((text[end : field.end()], f"{quote}[redacted]{quote}"))
            end = value.end()
    parts.append(text[end:])
    return "".join(parts)


_INVALID_DISPLAY = re.compile(r"[\x00\ud800-\udfff]")


def display_text(text: str) -> str:
    """Keep recorded text representable as UTF-8 and in Postgres JSONB."""
    return _INVALID_DISPLAY.sub("\ufffd", text)


def _private_values():
    """Snapshot only for the duration of one synchronous operation. A later job may rotate credentials."""
    private = set()
    for key, value in os.environ.items():
        if (
            key != "PWD"
            and len(value) >= 8
            and (SECRET_KEY.search(key) or key in _CONFIGURED_NAMES or key in _HEADER_NAMES)
        ):
            private.add(value)
            if key in _HEADER_NAMES:
                try:
                    headers = json.loads(value)
                except (ValueError, RecursionError):
                    continue
                if isinstance(headers, dict):
                    for item in headers.values():
                        if isinstance(item, str) and len(item) >= 8:
                            private.add(item)
    # Masking a prefix first can otherwise leave the rest of a longer value exposed.
    return sorted(private, key=len, reverse=True)


def _redact(text: str, email: re.Pattern[str], private, *, fields=True) -> str:
    text = _redact_keys(text)
    for value in private:
        text = text.replace(value, "[redacted]")
    text = _USERINFO.sub(r"\1[redacted]@", text)
    if fields:
        text = _redact_fields(text)
    text = _DATABASE_URL.sub("[database URL redacted]", text)
    text = _AUTHORIZATION.sub("[authorization redacted]", text)
    text = email.sub("[email redacted]", text)
    text = _JWT.sub("[JWT redacted]", text)
    return PROVIDER_TOKEN.sub("[redacted]", text)


def redact_text(text: str, limit: int = 2000) -> str:
    return display_text(_redact(text, _EMAIL, _private_values())[:limit])


def diff_redactor():
    """Use one consistent set of configured values across all files in an incoming patch."""
    private = _private_values()

    def redact_diff(block: str, *, fields=True, test_fixture=False) -> str:
        # Always screen an entire file before splitting it into batches.
        email = _FIXTURE_EMAIL if test_fixture else _DIFF_EMAIL
        return display_text(_redact(block, email, private, fields=fields))

    return redact_diff


def redact_diff(block: str, *, fields=True, test_fixture=False) -> str:
    """Redact one standalone diff with the current environment."""
    return diff_redactor()(block, fields=fields, test_fixture=test_fixture)


_sanitizer = ContextVar("opswatch_sanitizer", default=None)


@contextmanager
def sanitizing_batch():
    """Reuse one secret snapshot inside a synchronous batch, never across jobs or awaits."""
    private = _private_values()

    @lru_cache(maxsize=256)
    def clean(text: str):
        return _sanitize(text, 0, private)

    token = _sanitizer.set((private, clean))
    try:
        yield
    finally:
        _sanitizer.reset(token)
        clean.cache_clear()


def sanitize(value: Any, depth: int = 0) -> Any:
    if not isinstance(value, (str, list, dict)):
        return "[truncated]" if depth > 6 else value
    if batch := _sanitizer.get():
        private, clean = batch
        if isinstance(value, str) and depth <= 6 and len(value) <= 512:
            return clean(value)
        return _sanitize(value, depth, private)
    return _sanitize(value, depth, _private_values())


def _sanitize(value: Any, depth: int, private) -> Any:
    if depth > 6:
        return "[truncated]"
    if isinstance(value, dict):
        return {
            display_text(str(k)): "[redacted]"
            if SECRET_KEY.search(str(k))
            else _sanitize(v, depth + 1, private)
            for k, v in list(value.items())[:30]
        }
    if isinstance(value, list):
        return [_sanitize(v, depth + 1, private) for v in value[:20]]
    if isinstance(value, str):
        return display_text(_redact(value, _EMAIL, private)[:2000])
    return value


def scrub_sql(query: str) -> str:
    # Query texts can contain literals even when pg_stat_statements normalizes most values.
    query = re.sub(r"\$([a-zA-Z_][a-zA-Z_0-9]*|)\$.*?\$\1\$", "?", query, flags=re.S)
    query = re.sub(r"'(?:''|[^'])*'", "?", query)
    query = re.sub(r"/\*.*?\*/|--[^\n]*", " ", query, flags=re.S)
    return redact_text(query, 1600)
