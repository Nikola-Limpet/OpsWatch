"""Partition already-filtered Git diffs. No raw PR data belongs in this module."""

from __future__ import annotations

import re

MAX_PATCH_BYTES = 128 * 1024
MAX_DIFF_BYTES = 32 * 1024 * 1024
_HUNK = re.compile(r"^@@ -(\d{1,10})(?:,(\d{1,10}))? \+(\d{1,10})(?:,(\d{1,10}))? @@", re.M)
_INVALID = "Cannot safely split this diff. Inspect the changes manually."


def diff_lines(text):
    """Iterate Git's LF-delimited lines without allocating a second copy of a large file."""
    start = 0
    while (end := text.find("\n", start)) != -1:
        yield text[start : end + 1]
        start = end + 1
    if start < len(text):
        yield text[start:]


def _line_parts(line, capacity):
    # Slice encoded data once. Re-encoding the remaining tail for each piece
    # would make review of a single minified line quadratic.
    data = line[1:].removesuffix("\n").encode()
    start = 0
    while start < len(data):
        end = min(start + capacity, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        yield start, line[0] + data[start:end].decode() + "\n"
        start = end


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

    for line in lines:
        if line[0] not in " +-\\":
            raise ValueError(_INVALID)
        width = len(line.encode())
        if body and size + width > capacity:
            yield frame("".join(body))
            old, new = old + removed, new + added
            body, size, removed, added = [], 0, 0, 0
        removed += line[0] in " -"
        added += line[0] in " +"
        if width <= capacity:
            body.append(line)
            size += width
        else:
            for offset, part in _line_parts(line, capacity - 2):
                yield frame(part, f" [line fragment at UTF-8 byte {offset}]")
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
