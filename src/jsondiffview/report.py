"""A stable, ordered list of changes over the semantic tree."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice

from .model import (
    DiffNode,
    DiffStatus,
    JsonNumber,
    MatchEvidence,
    MatchKind,
    json_kind,
)
from .pointers import to_pointer
from .terminal import requires_visible_escape

SCHEMA = "jsondiffview/v1"
_PREFIXES = {"added": "+", "removed": "-", "modified": "~", "moved": ">"}
# A member can contain both a key and a value that expand twelvefold when
# escaped as ASCII. Keep their combined size below 100 KiB per field.
_CHUNK_CHARS = 4_096
_encode_string = json.JSONEncoder(ensure_ascii=True).encode


@dataclass(frozen=True, slots=True)
class _Change:
    kind: str
    node: DiffNode
    match: MatchEvidence | None = None

    def paths(self) -> tuple[str | None, str | None]:
        before, after = self.node.old_path, self.node.new_path
        old = to_pointer(before) if before is not None else None
        if before == after:
            return old, old
        return old, to_pointer(after) if after is not None else None

    def record(self, values: bool) -> dict[str, object]:
        node = self.node
        old, new = self.paths()
        result: dict[str, object] = {
            "kind": self.kind,
            "old_path": old,
            "new_path": new,
            "old_type": json_kind(node.old) if old is not None else None,
            "new_type": json_kind(node.new) if new is not None else None,
        }
        if self.match is not None:
            # Moves describe order only. Repeating an entire subtree here
            # would duplicate the separately reported edits inside it.
            match: dict[str, object] = {"kind": self.match.kind.value}
            if self.match.kind is MatchKind.IDENTITY:
                match["key"] = self.match.key
                if values:
                    match["value"] = self.match.key_value
            result["match"] = match
        elif values:
            if old is not None:
                result["old"] = node.old
            if new is not None:
                result["new"] = node.new
        return result


def _changes(node: DiffNode) -> Iterator[_Change]:
    """A whole added, removed or replaced subtree is one change."""

    if node.status is DiffStatus.UNCHANGED:
        return
    if node.object_members:
        for member in node.object_members:
            yield from _changes(member.node)
    elif node.array_entries:
        for entry in node.array_entries:
            if entry.moved:
                assert entry.evidence is not None
                yield _Change("moved", entry.node, entry.evidence)
            yield from _changes(entry.node)
    else:
        yield _Change(node.status.value, node)


def counts(node: DiffNode) -> dict[str, int]:
    result = dict.fromkeys(_PREFIXES, 0)
    for change in _changes(node):
        result[change.kind] += 1
    result["total"] = sum(result.values())
    return result


def stat_line(node: DiffNode) -> str:
    totals = counts(node)
    noun = "change" if totals["total"] == 1 else "changes"
    parts = ", ".join(f"{totals[kind]} {kind}" for kind in _PREFIXES)
    return f"{totals['total']} {noun} ({parts})\n"


def _quoted_pointer(path: str) -> str:
    # Keep ordinary Unicode readable and every pointer on one terminal line.
    text = json.dumps(path, ensure_ascii=False)
    if text.isascii() and "\x7f" not in text:
        return text
    return "".join(
        f"\\u{ord(char):04x}" if requires_visible_escape(char) else char
        for char in text
    )


def _path_line(change: _Change) -> str:
    old, new = change.paths()
    if old is not None and new is not None and old != new:
        label = f"{_quoted_pointer(old)} -> {_quoted_pointer(new)}"
    else:
        path = new if new is not None else old
        assert path is not None
        label = _quoted_pointer(path)
        if change.kind == "moved":
            label += " (relative order changed)"
    return f"{_PREFIXES[change.kind]} {label}\n"


def path_lines(node: DiffNode, *, offset: int, limit: int | None) -> Iterator[str]:
    shown = total = 0
    for index, change in enumerate(_changes(node)):
        total += 1
        if index >= offset and (limit is None or shown < limit):
            yield _path_line(change)
            shown += 1
    if total > shown:
        yield f"… {total - shown} omitted ({total} total)\n"


def _page(
    node: DiffNode, values: bool, offset: int, limit: int | None
) -> Iterator[_Change]:
    if not isinstance(values, bool):
        raise TypeError("values must be a boolean")
    for name, value in (("offset", offset), ("limit", limit)):
        if name == "limit" and value is None:
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(f"{name} must be an integer")
        if not 0 <= value <= sys.maxsize:
            raise ValueError(f"{name} must be between 0 and {sys.maxsize}")
    stop = None if limit is None else min(offset + limit, sys.maxsize)
    return islice(_changes(node), offset, stop)


def _native(value: object) -> object:
    """Detach Python output from the tree and retain exact numeric types."""

    if isinstance(value, JsonNumber):
        return value.value
    if isinstance(value, dict):
        return {key: _native(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_native(child) for child in value]
    return value


def records(
    node: DiffNode, *, values: bool, offset: int, limit: int | None
) -> Iterator[dict[str, object]]:
    for change in _page(node, values, offset, limit):
        yield {k: _native(v) for k, v in change.record(values).items()}


def _scalar(value: object) -> str | None:
    """Return one complete token, or None when the value needs streaming."""

    if isinstance(value, str):
        return _encode_string(value) if len(value) <= _CHUNK_CHARS else None
    if isinstance(value, JsonNumber):
        return value.lexeme
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    return None


def _encode(value: object) -> Iterator[str]:
    """Batch adjacent fields while streaming long strings and subtrees."""

    if isinstance(value, dict):
        # Most changes fit in one chunk. Avoid sending every key, colon and
        # value through several generators, but never buffer a whole subtree.
        parts = ["{"]
        size = 1
        for index, (key, child) in enumerate(value.items()):
            if index:
                parts.append(",")
                size += 1
            token = _scalar(child) if len(key) <= _CHUNK_CHARS else None
            if token is not None:
                parts.append(_encode_string(key) + ":" + token)
                size += len(parts[-1])
                if size < _CHUNK_CHARS:
                    continue
            yield "".join(parts)
            parts.clear()
            size = 0
            if token is None:
                yield from _encode(key)
                yield ":"
                yield from _encode(child)
        parts.append("}")
        yield "".join(parts)
    elif isinstance(value, list):
        yield "["
        for index, child in enumerate(value):
            if index:
                yield ","
            yield from _encode(child)
        yield "]"
    else:
        token = _scalar(value)
        if token is not None:
            yield token
            return
        assert isinstance(value, str)
        # Each slice consists of complete code points. Remove the surrounding
        # quotes so that the result is a single JSON string.
        yield '"'
        for start in range(0, len(value), _CHUNK_CHARS):
            yield _encode_string(value[start : start + _CHUNK_CHARS])[1:-1]
        yield '"'


def json_chunks(
    node: DiffNode, *, values: bool, offset: int, limit: int | None
) -> Iterator[str]:
    """Write the same envelope and exact totals for every result page."""

    page = _page(node, values, offset, limit)
    totals = counts(node)
    total = totals["total"]
    remaining = max(0, total - offset)
    shown = remaining if limit is None else min(remaining, limit)
    header = {
        "schema": SCHEMA,
        "equal": node.status is DiffStatus.UNCHANGED,
        "values": values,
        "counts": totals,
        "offset": offset,
        "omitted": total - shown,
    }
    yield json.dumps(header, separators=(",", ":"))[:-1] + ',"changes":['
    for index, change in enumerate(page):
        if index:
            yield ","
        yield from _encode(change.record(values))
    yield "]}\n"
