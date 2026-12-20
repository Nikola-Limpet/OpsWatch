"""Partition already-filtered Git diffs. No raw PR data belongs in this module."""

from __future__ import annotations

import re
from math import ceil

MAX_PATCH_BYTES = 128 * 1024
MAX_DIFF_BYTES = 32 * 1024 * 1024
_HUNK = re.compile(r"^@@ -(\d{1,10})(?:,(\d{1,10}))? \+(\d{1,10})(?:,(\d{1,10}))? @@", re.M)
_INVALID = "Cannot safely split this diff. Inspect the changes manually."
_NO_NEWLINE = "\\ No newline at end of file"


def diff_lines(text):
    """Iterate Git's LF-delimited lines without allocating a second copy of a large file."""
    start = 0
    while (end := text.find("\n", start)) != -1:
        yield text[start : end + 1]
        start = end + 1
    if start < len(text):
        yield text[start:]


def _source_lines(lines):
    # Git inserts this marker between the old and new sides of a replacement.
    # Keep it attached to its source line so it cannot split a pair.
    previous = None
    for line in lines:
        if line.removesuffix("\n") == _NO_NEWLINE and previous is not None:
            yield previous + line
            previous = None
            continue
        if previous is not None:
            yield previous
        previous = line
    if previous is not None:
        yield previous


def _changes(lines):
    # Keep an adjacent removal and insertion together. In particular, a
    # minified file can be a whole PR-sized replacement on just two lines.
    pending = None
    for line in _source_lines(lines):
        if line[0] not in " +-\\":
            raise ValueError(_INVALID)
        if pending is not None:
            if line.startswith("+"):
                yield (pending, line)
                pending = None
                continue
            yield (pending,)
            pending = None
        if line.startswith("-"):
            pending = line
        else:
            yield (line,)
    if pending is not None:
        yield (pending,)


def _line_parts(line, count):
    # Cut proportional UTF-8 ranges. If one side is too short to divide,
    # repeat it as context at offset zero for each part of its replacement.
    body, _, marker = line[1:].partition("\n")
    data = body.encode()
    start = 0
    for part in range(1, count + 1):
        if len(data) < 4 * count:
            yield 0, line
            continue
        end = len(data) * part // count
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        suffix = marker if part == count else ""
        yield start, line[0] + data[start:end].decode() + "\n" + suffix
        start = end


def _fragments(change, capacity):
    # Leave room for the change marker, LF and UTF-8 boundary adjustment.
    width = capacity // len(change) - len(_NO_NEWLINE) - 8
    count = max(ceil(len(line.encode()) / width) for line in change)
    parts = [_line_parts(line, count) for line in change]
    for group in zip(*parts, strict=True):
        if len(group) == 1:
            note = f" [line fragment at UTF-8 byte {group[0][0]}]"
        else:
            note = f" [paired fragments at UTF-8 bytes -{group[0][0]} +{group[1][0]}]"
        yield "".join(text for _, text in group), note


def _split_hunk(hunk, budget):
    lines = diff_lines(hunk)
    match = _HUNK.match(next(lines))
    if not match:
        raise ValueError(_INVALID)
    # Track the next source and destination lines. A range of zero lines
    # refers to the line BEFORE the insertion/deletion.
    old = int(match[1]) + (match[2] == "0")
    new = int(match[3]) + (match[4] == "0")
    capacity = budget - 128  # room for both ranges and a long-line annotation
    body, size = [], 0
    removed = added = 0

    def frame(text, note=""):
        return f"@@ -{old - (removed == 0)},{removed} +{new - (added == 0)},{added} @@{note}\n" + text

    for change in _changes(lines):
        width = sum(len(line.encode()) for line in change)
        if body and size + width > capacity:
            yield frame("".join(body))
            old, new = old + removed, new + added
            body, size, removed, added = [], 0, 0, 0
        removed += change[0][0] in " -"
        added += change[-1][0] in " +"
        if width <= capacity:
            body.extend(change)
            size += width
        else:
            for part, note in _fragments(change, capacity):
                yield frame(part, note)
            old, new = old + removed, new + added
            removed = added = 0
    if body:
        yield frame("".join(body))


def _large_file(block):
    starts = [m.start() for m in _HUNK.finditer(block)]
    if not starts:
        raise ValueError(_INVALID)
    header = block[: starts[0]]
    budget = MAX_PATCH_BYTES - len(header.encode())
    if budget < MAX_PATCH_BYTES // 2:
        raise ValueError(_INVALID)
    pieces, size = [header], 0
    for start, end in zip(starts, [*starts[1:], len(block)], strict=True):
        hunk = block[start:end]
        fragments = (hunk,) if len(hunk.encode()) <= budget else _split_hunk(hunk, budget)
        for part in fragments:
            width = len(part.encode())
            if size + width > budget:
                yield "".join(pieces)
                pieces, size = [header], 0
            pieces.append(part)
            size += width
    if size:
        yield "".join(pieces)


def pack_files(files):
    """Prefer intact files, then intact hunks. Preserve Git order and every safe change."""
    pending, size = [], 0
    for block in files:
        pieces = _large_file(block) if len(block.encode()) > MAX_PATCH_BYTES else (block,)
        for piece in pieces:
            width = len(piece.encode())
            if pending and size + width > MAX_PATCH_BYTES:
                yield "".join(pending)
                pending, size = [], 0
            pending.append(piece)
            size += width
    if pending:
        yield "".join(pending)
