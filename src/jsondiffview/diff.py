"""Build the semantic tree without deciding how much context to show."""

from __future__ import annotations

from collections.abc import Container, Iterable, Iterator
from dataclasses import dataclass
from typing import TypeVar

from .model import (
    AlignmentBasis,
    ArrayEntry,
    ArrayMode,
    DiffNode,
    DiffStatus,
    JsonPath,
    JsonValue,
    ObjectMember,
)
from .parser import strict_equal

DEFAULT_MATCH_KEYS = ("id", "key", "name", "title")
_Key = TypeVar("_Key", str, int)


def build_diff(
    old: JsonValue,
    new: JsonValue,
    match_keys: tuple[str, ...] = DEFAULT_MATCH_KEYS,
    *,
    array_mode: ArrayMode = ArrayMode.MATCH,
    old_path: JsonPath | None = (),
    new_path: JsonPath | None = (),
) -> DiffNode:
    """Compare selected values. A missing path differs from a present null."""

    return _Builder(match_keys, array_mode).node(old, new, old_path, new_path)


def _removals(
    old_keys: Iterable[_Key], surviving: Container[_Key]
) -> tuple[dict[_Key, list[_Key]], list[_Key]]:
    """Attach each removal to the next surviving key in the old document."""

    anchors: dict[_Key, list[_Key]] = {}
    pending: list[_Key] = []
    for key in old_keys:
        if key not in surviving:
            pending.append(key)
        elif pending:
            anchors[key] = pending
            pending = []
    return anchors, pending


@dataclass(frozen=True, slots=True)
class _Builder:
    match_keys: tuple[str, ...]
    array_mode: ArrayMode

    def node(
        self,
        old: JsonValue,
        new: JsonValue,
        old_path: JsonPath | None,
        new_path: JsonPath | None,
    ) -> DiffNode:
        if old_path is None:
            assert new_path is not None
            return DiffNode(DiffStatus.ADDED, None, new, None, new_path)
        if new_path is None:
            return DiffNode(DiffStatus.REMOVED, old, None, old_path, None)
        if strict_equal(old, new):
            return DiffNode(DiffStatus.UNCHANGED, old, new, old_path, new_path)

        members: tuple[ObjectMember, ...] = ()
        entries: tuple[ArrayEntry, ...] = ()
        if isinstance(old, dict) and isinstance(new, dict):
            members = tuple(self._members(old, new, old_path, new_path))
        elif isinstance(old, list) and isinstance(new, list):
            entries = tuple(self._entries(old, new, old_path, new_path))
        return DiffNode(
            DiffStatus.MODIFIED, old, new, old_path, new_path, members, entries
        )

    def _members(
        self,
        old: dict[str, JsonValue],
        new: dict[str, JsonValue],
        old_path: JsonPath,
        new_path: JsonPath,
    ) -> Iterator[ObjectMember]:
        def removed(key: str) -> ObjectMember:
            return ObjectMember(key, self.node(old[key], None, (*old_path, key), None))

        anchors, trailing = _removals(old, new)
        for key, value in new.items():
            for gone in anchors.get(key, ()):
                yield removed(gone)
            before = (*old_path, key) if key in old else None
            yield ObjectMember(
                key, self.node(old.get(key), value, before, (*new_path, key))
            )
        for gone in trailing:
            yield removed(gone)

    def _entries(
        self,
        old: list[JsonValue],
        new: list[JsonValue],
        old_path: JsonPath,
        new_path: JsonPath,
    ) -> Iterator[ArrayEntry]:
        def removed(index: int) -> ArrayEntry:
            return ArrayEntry(
                self.node(old[index], None, (*old_path, index), None), index, None
            )

        def added(index: int) -> ArrayEntry:
            return ArrayEntry(
                self.node(None, new[index], None, (*new_path, index)), None, index
            )

        if self.array_mode is ArrayMode.INDEX:
            for index in range(min(len(old), len(new))):
                child = self.node(
                    old[index], new[index], (*old_path, index), (*new_path, index)
                )
                yield ArrayEntry(child, index, index, AlignmentBasis.INDEX)
            for index in range(len(new), len(old)):
                yield removed(index)
            for index in range(len(old), len(new)):
                yield added(index)
            return

        from .matching import match_array

        # Matches are already in new-document order. Only build an index when
        # some old entries disappeared and need an anchor.
        matches = match_array(old, new, self.match_keys)
        anchors: dict[int, list[int]] = {}
        trailing: list[int] = []
        if len(matches) < len(old):
            anchors, trailing = _removals(
                range(len(old)), {pair.old_index for pair in matches}
            )
        cursor = 0
        for pair in matches:
            i, j = pair.old_index, pair.new_index
            for index in range(cursor, j):
                yield added(index)
            for index in anchors.get(i, ()):
                yield removed(index)
            child = self.node(old[i], new[j], (*old_path, i), (*new_path, j))
            yield ArrayEntry(
                child, i, j, pair.alignment_basis, pair.evidence, pair.moved
            )
            cursor = j + 1
        for index in range(cursor, len(new)):
            yield added(index)
        for index in trailing:
            yield removed(index)
