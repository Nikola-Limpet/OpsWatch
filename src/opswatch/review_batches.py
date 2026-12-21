"""Partition already-filtered Git diffs. No raw PR data belongs in this module."""

from __future__ import annotations

import re
from collections import deque
from math import ceil
from typing import NamedTuple

MAX_PATCH_BYTES = 128 * 1024
MAX_DIFF_BYTES = 32 * 1024 * 1024
HUNK = re.compile(r"^@@ -(\d{1,10})(?:,(\d{1,10}))? \+(\d{1,10})(?:,(\d{1,10}))? @@", re.M)
_INVALID = "Cannot safely split this diff. Inspect the changes manually."
_NO_NEWLINE = "\\ No newline at end of file"
_ELIDE_CONTEXT = 512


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


def _utf8_start(data, index):
    while index < len(data) and data[index] & 0xC0 == 0x80:
        index += 1
    return index


def _utf8_end(data, index):
    while index > 0 and index < len(data) and data[index] & 0xC0 == 0x80:
        index -= 1
    return index


def _common_prefix_len(a, b):
    limit = min(len(a), len(b))
    i = 0
    step = 4096
    while i + step <= limit and a[i : i + step] == b[i : i + step]:
        i += step
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def _common_suffix_len(a, b, limit):
    i = 0
    step = 4096
    while i + step <= limit and a[len(a) - i - step : len(a) - i] == b[len(b) - i - step : len(b) - i]:
        i += step
    while i < limit and a[len(a) - 1 - i] == b[len(b) - 1 - i]:
        i += 1
    return i


def _trim_pair(old_line, new_line):
    # Minified files often change a few bytes inside a >100 KiB single line.
    # Keep surrounding context and elide long identical prefixes/suffixes so
    # reviewers see the actual change instead of misaligned unchanged slices.
    old_body, _, old_marker = old_line[1:].partition("\n")
    new_body, _, new_marker = new_line[1:].partition("\n")
    old_data = old_body.encode()
    new_data = new_body.encode()

    prefix = _utf8_end(old_data, _common_prefix_len(old_data, new_data))
    suffix = _common_suffix_len(old_data, new_data, min(len(old_data), len(new_data)) - prefix)
    while suffix > 0 and old_data[len(old_data) - suffix] & 0xC0 == 0x80:
        suffix -= 1

    start = _utf8_start(old_data, prefix - _ELIDE_CONTEXT) if prefix > _ELIDE_CONTEXT else 0
    # Keep the tail intact when EOF newline status differs so that change is never hidden.
    tail_drop = suffix - _ELIDE_CONTEXT if suffix > _ELIDE_CONTEXT and old_marker == new_marker else 0
    old_end = _utf8_end(old_data, len(old_data) - tail_drop) if tail_drop else len(old_data)
    new_end = len(new_data) - (len(old_data) - old_end)

    if start == 0 and old_end == len(old_data):
        return (old_line, new_line), (0, 0), False

    old_suffix = old_marker if old_end == len(old_data) else ""
    new_suffix = new_marker if new_end == len(new_data) else ""
    trimmed_old = old_line[0] + old_data[start:old_end].decode() + "\n" + old_suffix
    trimmed_new = new_line[0] + new_data[start:new_end].decode() + "\n" + new_suffix
    return (trimmed_old, trimmed_new), (start, start), True


def _line_parts(line, count, base_offset=0):
    # Cut proportional UTF-8 ranges. If one side is too short to divide,
    # repeat it as context at base_offset for each part of its replacement.
    body, _, marker = line[1:].partition("\n")
    data = body.encode()
    start = 0
    for part in range(1, count + 1):
        if len(data) < 4 * count:
            yield base_offset, line
            continue
        end = len(data) * part // count
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        suffix = marker if part == count else ""
        yield base_offset + start, line[0] + data[start:end].decode() + "\n" + suffix
        start = end


def _fragments(change, capacity, *, base_offsets=None, elided=False):
    # Leave room for the change marker, LF and UTF-8 boundary adjustment.
    offsets = base_offsets or (0,) * len(change)
    width = capacity // len(change) - len(_NO_NEWLINE) - 8
    count = max(ceil(len(line.encode()) / width) for line in change)
    parts = [_line_parts(line, count, offset) for line, offset in zip(change, offsets, strict=True)]
    tail = "; unchanged edges elided" if elided else ""
    for group in zip(*parts, strict=True):
        if len(group) == 1:
            note = f" [line fragment at UTF-8 byte {group[0][0]}]"
        else:
            note = f" [paired fragments at UTF-8 bytes -{group[0][0]} +{group[1][0]}{tail}]"
        yield "".join(text for _, text in group), note


def _split_hunk(hunk, budget, *, on_elide=None):
    lines = diff_lines(hunk)
    match = HUNK.match(next(lines))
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
            trimmed, offsets, elided = (
                _trim_pair(change[0], change[1]) if len(change) == 2 else (change, (0,), False)
            )
            if elided and on_elide is not None:
                on_elide()
            trimmed_width = sum(len(line.encode()) for line in trimmed)
            if elided and trimmed_width <= capacity:
                note = (
                    f" [paired fragments at UTF-8 bytes -{offsets[0]} +{offsets[1]}; unchanged edges elided]"
                )
                yield frame("".join(trimmed), note)
            else:
                for part, note in _fragments(trimmed, capacity, base_offsets=offsets, elided=elided):
                    yield frame(part, note)
            old, new = old + removed, new + added
            removed = added = 0
    if body:
        yield frame("".join(body))


def _large_file(block, *, on_elide=None):
    starts = [m.start() for m in HUNK.finditer(block)]
    if not starts:
        raise ValueError(_INVALID)
    header = block[: starts[0]]
    budget = MAX_PATCH_BYTES - len(header.encode())
    if budget < MAX_PATCH_BYTES // 2:
        raise ValueError(_INVALID)
    pieces, size = [header], 0
    for start, end in zip(starts, [*starts[1:], len(block)], strict=True):
        hunk = block[start:end]
        fragments = (hunk,) if len(hunk.encode()) <= budget else _split_hunk(hunk, budget, on_elide=on_elide)
        for part in fragments:
            width = len(part.encode())
            if size + width > budget:
                yield "".join(pieces)
                pieces, size = [header], 0
            pieces.append(part)
            size += width
    if size:
        yield "".join(pieces)


class _Batch(NamedTuple):
    blocks: list[str]
    size: int


def _intact_batches(files, on_elide):
    pending, size = [], 0
    for block in files:
        pieces = _large_file(block, on_elide=on_elide) if len(block.encode()) > MAX_PATCH_BYTES else (block,)
        for piece in pieces:
            width = len(piece.encode())
            if pending and size + width > MAX_PATCH_BYTES:
                yield _Batch(pending, size)
                pending, size = [], 0
            pending.append(piece)
            size += width
    if pending:
        yield _Batch(pending, size)


def _compact(first: _Batch, middle: _Batch, last: _Batch):
    """Save a pair of reviewer calls when three batches fit in two at an existing hunk boundary."""
    spare = MAX_PATCH_BYTES - first.size
    needed = middle.size + last.size - MAX_PATCH_BYTES
    if not 0 < needed < spare:
        return None
    # Greedy packing already ruled out moving this entire file. Try only
    # whole hunks in Git order, accounting for the repeated header in bytes.
    block = middle.blocks[0]
    hunks = HUNK.finditer(block)
    start = next(hunks, None)
    if not start:
        return None
    offset = start.start()
    header = block[:offset]
    if any(not line.startswith(("index ", "--- ", "+++ ")) for line in header.split("\n")[1:-1]):
        # Keep file-level changes such as renames and mode switches together.
        return None
    available = spare - len(header.encode())
    moved = 0
    for match in hunks:
        cut = match.start()
        moved += len(block[offset:cut].encode())
        if moved > available:
            return None
        if moved >= needed:
            return (
                "".join([*first.blocks, block[:cut]]),
                "".join([header, block[cut:], *middle.blocks[1:], *last.blocks]),
            )
        offset = cut
    return None


def pack_files(files, *, on_elide=None):
    """Prefer intact files, then intact hunks. Preserve Git order and every safe change."""
    pending = deque()
    for batch in _intact_batches(files, on_elide):
        pending.append(batch)
        if len(pending) == 3:
            if pair := _compact(*pending):
                yield from pair
                pending.clear()
            else:
                yield "".join(pending.popleft().blocks)
    for batch in pending:
        yield "".join(batch.blocks)
