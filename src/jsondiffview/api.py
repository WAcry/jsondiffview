"""Public comparison API. Input strings are JSON text, never file names."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from . import report
from .diff import DEFAULT_MATCH_KEYS, build_diff
from .model import (
    ArrayMode,
    DiffNode,
    DiffStatus,
    InputError,
    JsonPath,
    JsonValue,
    View,
    bounded_text_repr,
)
from .parser import _parse_text, decode_json_bytes, strict_equal
from .pointers import omit_fields, select


@dataclass(frozen=True, slots=True, eq=False)
class Comparison:
    """One comparison with independent text and structured projections."""

    _tree: DiffNode = field(repr=False)

    @property
    def equal(self) -> bool:
        return self._tree.status is DiffStatus.UNCHANGED

    @property
    def counts(self) -> dict[str, int]:
        """Count every change, including moves and their separate nested edits."""

        return report.counts(self._tree)

    def changes(
        self, *, values: bool = True, offset: int = 0, limit: int | None = None
    ) -> Iterator[dict[str, object]]:
        """Yield independent records with Python int and Decimal numbers."""

        return report.records(self._tree, values=values, offset=offset, limit=limit)

    def to_json(
        self, *, values: bool = True, offset: int = 0, limit: int | None = None
    ) -> str:
        """Encode the CLI's versioned JSON report with exact number spellings."""

        return "".join(
            report.json_chunks(self._tree, values=values, offset=offset, limit=limit)
        )

    def render(self, *, view: str = "review", color: bool = False) -> str:
        """Return annotated review text, or an empty string for equal inputs."""

        if not isinstance(color, bool):
            raise TypeError("color must be a boolean")
        return "".join(self._text(View(view), color=color))

    def _text(self, view: View, *, color: bool) -> Iterator[str]:
        from .color import iter_serialize
        from .render import iter_render_diff

        return iter_serialize(iter_render_diff(self._tree, view), color=color)


@dataclass(frozen=True, slots=True)
class _Pair:
    """Selected subtrees keep their absolute source paths on both sides."""

    old_path: JsonPath | None
    old: JsonValue
    new_path: JsonPath | None
    new: JsonValue

    @classmethod
    def from_selections(
        cls,
        before: tuple[JsonPath, JsonValue] | None,
        after: tuple[JsonPath, JsonValue] | None,
        at: str,
    ) -> _Pair:
        if before is None and after is None:
            raise InputError(
                f"JSON Pointer {bounded_text_repr(at)} does not exist in either input."
            )
        old_path, old_value = before or (None, None)
        new_path, new_value = after or (None, None)
        return cls(old_path, old_value, new_path, new_value)

    def equal(self) -> bool:
        return (
            self.old_path is not None
            and self.new_path is not None
            and strict_equal(self.old, self.new)
        )

    def compare(self, keys: tuple[str, ...], mode: ArrayMode) -> Comparison:
        return Comparison(
            build_diff(
                self.old,
                self.new,
                keys,
                old_path=self.old_path,
                new_path=self.new_path,
                array_mode=mode,
            )
        )


def _strings(values: Sequence[str], name: str) -> tuple[str, ...]:
    if (
        isinstance(values, (str, bytes))
        or not isinstance(values, Sequence)
        or not all(isinstance(value, str) for value in values)
    ):
        raise TypeError(f"{name} must be a sequence of strings")
    return tuple(values)


def _match_keys(keys: Sequence[str] | None, mode: ArrayMode) -> tuple[str, ...]:
    if keys is None:
        return DEFAULT_MATCH_KEYS
    if mode is ArrayMode.INDEX:
        raise InputError("--match-key cannot be used with --array-mode index.")
    fields = _strings(keys, "match_keys")
    seen: set[str] = set()
    for key in fields:
        if key in seen:
            raise InputError(f"duplicate --match-key value {bounded_text_repr(key)}.")
        seen.add(key)
    return fields


def _parse(document: bytes | str, source: str) -> JsonValue:
    if isinstance(document, bytes):
        return decode_json_bytes(document, source)
    if isinstance(document, str):
        if not document.isascii() and re.search(r"[\ud800-\udfff]", document):
            raise InputError(f"{source}: input is not valid UTF-8 text.")
        return _parse_text(document.removeprefix("\ufeff"), source)
    raise TypeError(f"{source} must be JSON text or UTF-8 bytes")


def _select(
    document: bytes | str, source: str, at: str, ignore: tuple[str, ...]
) -> tuple[JsonPath, JsonValue] | None:
    """Release unselected branches before processing the next document."""

    return select(omit_fields(_parse(document, source), ignore), at)


def compare(
    old: str | bytes,
    new: str | bytes,
    *,
    match_keys: Sequence[str] | None = None,
    array_mode: str = "match",
    at: str = "",
    ignore: Sequence[str] = (),
) -> Comparison:
    """Compare strict JSON text or UTF-8 bytes, using the same rules as jdv."""

    if not isinstance(at, str):
        raise TypeError("at must be a JSON Pointer string")
    excluded = _strings(ignore, "ignore")
    mode = ArrayMode(array_mode)
    keys = _match_keys(match_keys, mode)
    pair = _Pair.from_selections(
        _select(old, "old", at, excluded),
        _select(new, "new", at, excluded),
        at,
    )
    return pair.compare(keys, mode)
