"""Grapheme-safe, display-aware, deterministically bounded string diffs."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from difflib import Match, SequenceMatcher
from enum import StrEnum
from itertools import islice
from typing import TypeAlias

import regex
from wcwidth import wcswidth

from .model import View

INLINE_TOKEN_UNIT_LIMIT = 2_048
INLINE_TOKEN_CELL_LIMIT = 1_000_000
MICRODIFF_GRAPHEME_LIMIT = 128
MICRODIFF_CELL_LIMIT = 16_384
MICRODIFF_SHARED_AFFIX = 3

BLOB_HARD_CODE_POINT_LIMIT = 512
BLOB_DENSE_CODE_POINT_LIMIT = 160
BLOB_OPAQUE_RUN_LIMIT = 96
BLOB_INTERIOR_CODE_POINT_LIMIT = 2_000_000
BLOB_MATCHER_UNIT_LIMIT = 16_384
BLOB_MATCHER_CELL_LIMIT = 16_000_000
BLOB_OPCODE_LIMIT = 4_096
BLOB_HUNK_LIMIT = 64
BLOB_MERGE_GAP_CELLS = 8

MULTILINE_MATCH_LINE_LIMIT = 50_000
MULTILINE_MATCH_CODE_POINT_LIMIT = 8_000_000
PATIENCE_LINE_VISIT_LIMIT = 2_000_000
SMALL_GAP_LINE_CELL_LIMIT = 4_000_000
SIMILAR_LINE_PAIR_CELL_LIMIT = 100_000
SIMILARITY_MATCHER_CELL_LIMIT = 8_000_000
SIMILARITY_LINE_CODE_POINT_LIMIT = 4_096
SIMILARITY_LINE_UNIT_LIMIT = 512
SIMILARITY_SCORE_THRESHOLD = 400

MULTILINE_DETAIL_ROW_LIMIT = 20_000
STRING_DETAIL_DISPLAY_CELL_LIMIT = 2_000_000

SUMMARY_CONTEXT_LINES = 1
REVIEW_CONTEXT_LINES = 2
SUMMARY_EXCERPT_CELLS = 48
REVIEW_EXCERPT_CELLS = 96
FULL_EXCERPT_CELLS = 160
EXCERPT_CODE_POINT_LIMIT = 512

# Inside a run, regional indicators pair from the first grapheme boundary.
# Avoid rechecking the entire preceding run for each flag. The final pair
# still goes through \X so it can include trailing marks and joiners.
_GRAPHEME_RE = regex.compile(r"\p{Regional_Indicator}{2}(?=\p{Regional_Indicator})|\X")
_LINE_RE = regex.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")
_REVERSE_BREAK_RE = regex.compile(r"\r\n|[\r\n]", regex.REVERSE)
_IDENT_START_RE = regex.compile(r"\A\p{L}[\p{L}\p{M}\p{Nd}]*\Z")
_IDENT_CONTINUE_RE = regex.compile(r"\A[\p{L}\p{M}\p{Nd}]+\Z")
_NUMBER_RE = regex.compile(r"\A\p{Nd}+\Z")
_SPACE_RE = regex.compile(r"\A[^\S\r\n]+\Z")
_PUNCT_RE = regex.compile(r"\A[-./:_=+?&@#%|\\]+\Z")
_BLOB_SEPARATORS = frozenset("-./:_=+?&@#%|\\")
_TEXT_SCAN_BLOCK = 4_096


@dataclass(frozen=True, slots=True)
class StringBudgets:
    """All deterministic admission and materialization limits."""

    inline_units: int = INLINE_TOKEN_UNIT_LIMIT
    inline_cells: int = INLINE_TOKEN_CELL_LIMIT
    micro_graphemes: int = MICRODIFF_GRAPHEME_LIMIT
    micro_cells: int = MICRODIFF_CELL_LIMIT
    multiline_lines: int = MULTILINE_MATCH_LINE_LIMIT
    multiline_code_points: int = MULTILINE_MATCH_CODE_POINT_LIMIT
    patience_line_visits: int = PATIENCE_LINE_VISIT_LIMIT
    small_gap_line_cells: int = SMALL_GAP_LINE_CELL_LIMIT
    similar_line_pair_cells: int = SIMILAR_LINE_PAIR_CELL_LIMIT
    similarity_matcher_cells: int = SIMILARITY_MATCHER_CELL_LIMIT
    blob_interior_code_points: int = BLOB_INTERIOR_CODE_POINT_LIMIT
    blob_units: int = BLOB_MATCHER_UNIT_LIMIT
    blob_cells: int = BLOB_MATCHER_CELL_LIMIT
    blob_opcodes: int = BLOB_OPCODE_LIMIT
    blob_hunks: int = BLOB_HUNK_LIMIT
    detail_rows: int = MULTILINE_DETAIL_ROW_LIMIT
    detail_display_cells: int = STRING_DETAIL_DISPLAY_CELL_LIMIT


DEFAULT_STRING_BUDGETS = StringBudgets()


class StringMode(StrEnum):
    """View-neutral string analysis strategy."""

    INLINE = "inline"
    MULTILINE = "multiline"
    BLOB = "blob"


class FragmentKind(StrEnum):
    """Semantic role of raw text inside an annotated string."""

    UNCHANGED = "unchanged"
    REMOVED = "removed"
    ADDED = "added"


class TokenKind(StrEnum):
    """Unicode-aware token classes used by inline and similarity matching."""

    IDENT = "ident"
    NUMBER = "number"
    SPACE = "space"
    PUNCT = "punct"
    OTHER = "other"


class FallbackReason(StrEnum):
    """Typed reason why a more detailed deterministic path was declined."""

    INLINE_UNITS = "inline_units"
    INLINE_CELLS = "inline_cells"
    MULTILINE_LINES = "multiline_lines"
    MULTILINE_CODE_POINTS = "multiline_code_points"
    PATIENCE_WORK = "patience_work"
    SMALL_GAP_CELLS = "small_gap_cells"
    PAIRING_CELLS = "pairing_cells"
    SIMILARITY_CELLS = "similarity_cells"
    MATCH_WORK = "match_work"
    BLOB_CODE_POINTS = "blob_code_points"
    BLOB_UNITS = "blob_units"
    BLOB_CELLS = "blob_cells"
    BLOB_OPCODES = "blob_opcodes"
    BLOB_HUNKS = "blob_hunks"
    DETAIL_ROWS = "detail_rows"
    DETAIL_CELLS = "detail_cells"


class LineKind(StrEnum):
    """Semantic role of one projected multiline detail row."""

    UNCHANGED = "unchanged"
    REMOVED = "removed"
    ADDED = "added"
    OMITTED = "omitted"
    REMOVED_OMITTED = "removed_omitted"
    ADDED_OMITTED = "added_omitted"


@dataclass(frozen=True, slots=True)
class Grapheme:
    text: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class StringToken:
    kind: TokenKind
    text: str
    start: int
    end: int

    @property
    def signature(self) -> tuple[TokenKind, str]:
        return (self.kind, self.text)


@dataclass(frozen=True, slots=True)
class TextFragment:
    """One raw semantic span with exact source-side code-point ranges."""

    text: str
    kind: FragmentKind
    old_start: int | None = None
    old_end: int | None = None
    new_start: int | None = None
    new_end: int | None = None


@dataclass(frozen=True, slots=True)
class StringWorkCounters:
    """Portable work observations; elapsed time never affects these values."""

    patience_line_visits: int = 0
    small_gap_line_cells: int = 0
    similar_line_pair_cells: int = 0
    similarity_matcher_cells: int = 0
    blob_units: int = 0
    blob_matcher_cells: int = 0
    blob_opcodes: int = 0


@dataclass(frozen=True, slots=True)
class ShortStringDiff:
    fragments: tuple[TextFragment, ...]
    fallback_reason: FallbackReason | None = None


@dataclass(frozen=True, slots=True)
class LogicalLine:
    body: str
    terminator: str
    text: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class LineRow:
    kind: LineKind
    text: str = ""
    count: int = 0
    fragments: tuple[TextFragment, ...] = ()
    old_line: int | None = None
    new_line: int | None = None
    omitted_code_points: int = 0


@dataclass(frozen=True, slots=True)
class MultilineStringDiff:
    old_line_count: int
    new_line_count: int
    old_code_point_count: int
    new_code_point_count: int
    rows: tuple[LineRow, ...]
    old_lines: tuple[LogicalLine, ...] | None
    new_lines: tuple[LogicalLine, ...] | None
    fallback_reason: FallbackReason | None = None
    work: StringWorkCounters = StringWorkCounters()

    @property
    def is_preview(self) -> bool:
        """True when rows sample a range instead of showing the full edit script."""

        return self.old_lines is None or self.fallback_reason in {
            FallbackReason.DETAIL_ROWS,
            FallbackReason.DETAIL_CELLS,
        }


@dataclass(frozen=True, slots=True)
class Excerpt:
    text: str
    omitted: int
    source_start: int = 0
    source_end: int = 0


@dataclass(frozen=True, slots=True)
class LongStringHunk:
    old_start: int
    old_end: int
    new_start: int
    new_end: int


@dataclass(frozen=True, slots=True)
class LongStringDiff:
    old_text: str
    new_text: str
    old_length: int
    new_length: int
    omitted_before: int
    omitted_after: int
    hunks: tuple[LongStringHunk, ...]
    fallback_reason: FallbackReason | None = None
    work: StringWorkCounters = StringWorkCounters()


@dataclass(frozen=True, slots=True)
class ProjectedLongStringHunk:
    old_start: int
    old_end: int
    new_start: int
    new_end: int
    old_excerpt: Excerpt
    new_excerpt: Excerpt


@dataclass(frozen=True, slots=True)
class ProjectedLongStringDiff:
    old_length: int
    new_length: int
    omitted_before: int
    omitted_after: int
    hunks: tuple[ProjectedLongStringHunk, ...]
    fallback_reason: FallbackReason | None
    work: StringWorkCounters


StringDiff: TypeAlias = ShortStringDiff | MultilineStringDiff | LongStringDiff
ProjectedStringDiff: TypeAlias = (
    ShortStringDiff | MultilineStringDiff | ProjectedLongStringDiff
)
Opcode: TypeAlias = tuple[str, int, int, int, int]
EscapeForWidth: TypeAlias = Callable[[str], str]


@dataclass(slots=True)
class _WorkLedger:
    patience_line_visits: int = 0
    small_gap_line_cells: int = 0
    similar_line_pair_cells: int = 0
    similarity_matcher_cells: int = 0

    def frozen(self, **changes: int) -> StringWorkCounters:
        values = {
            "patience_line_visits": self.patience_line_visits,
            "small_gap_line_cells": self.small_gap_line_cells,
            "similar_line_pair_cells": self.similar_line_pair_cells,
            "similarity_matcher_cells": self.similarity_matcher_cells,
            "blob_units": 0,
            "blob_matcher_cells": 0,
            "blob_opcodes": 0,
        }
        values.update(changes)
        return StringWorkCounters(**values)


@dataclass(frozen=True, slots=True)
class _RangeTask:
    old_start: int
    old_end: int
    new_start: int
    new_end: int


@dataclass(frozen=True, slots=True)
class _EmitTask:
    opcode: Opcode


@dataclass(frozen=True, slots=True)
class _Unit:
    signature: object
    start: int
    end: int


class _BoundedMatcher(SequenceMatcher[object]):
    """Keep all recursive searches within the admitted comparison matrix.

    A subrange search can revisit every occurrence of each symbol in the
    second sequence, even those before the subrange. Charge those candidate
    visits before each search. If the allowance runs out, retain equal runs
    at the same relative positions with a linear scan.
    """

    a: Sequence[object]
    b: Sequence[object]
    b2j: dict[object, list[int]]

    def __init__(self, old: Sequence[object], new: Sequence[object]) -> None:
        super().__init__(None, old, new, autojunk=False)
        self._remaining = len(old) * len(new)
        self.limited = False
        # If every old symbol present in the new sequence already matches at
        # its original index, a straight scan preserves all possible matches.
        self._aligned = len(old) == len(new) and all(
            a == b or a not in self.b2j for a, b in zip(old, new, strict=True)
        )

    def find_longest_match(
        self,
        alo: int = 0,
        ahi: int | None = None,
        blo: int = 0,
        bhi: int | None = None,
    ) -> Match:
        if ahi is None:
            ahi = len(self.a)
        if bhi is None:
            bhi = len(self.b)
        if not self._aligned and not self.limited:
            for index in range(alo, ahi):
                cost = len(self.b2j.get(self.a[index], ())) or 1
                if cost > self._remaining:
                    self.limited = True
                    break
                self._remaining -= cost
            else:
                return super().find_longest_match(alo, ahi, blo, bhi)

        # Only the first run is needed. SequenceMatcher resumes after it,
        # and can revisit the unmatched prefix at most once.
        limit = min(ahi - alo, bhi - blo)
        start = 0
        while start < limit and self.a[alo + start] != self.b[blo + start]:
            start += 1
        if start == limit:
            return Match(alo, blo, 0)
        end = start
        while end < limit and self.a[alo + end] == self.b[blo + end]:
            end += 1
        return Match(alo + start, blo + start, end - start)


def split_graphemes(text: str) -> tuple[Grapheme, ...]:
    """Segment exact UAX #29 extended graphemes without normalization."""

    return tuple(
        Grapheme(match.group(), match.start(), match.end())
        for match in _GRAPHEME_RE.finditer(text)
    )


def tokenize_string(text: str) -> tuple[StringToken, ...]:
    """Tokenize a string without gaps and without splitting graphemes."""

    tokens = _tokenize_string_limited(text, None)
    assert tokens is not None
    return tokens


def _tokenize_string_limited(
    text: str,
    limit: int | None,
) -> tuple[StringToken, ...] | None:
    # A homogeneous run has no interior token boundary to validate. In
    # particular, avoid walking an entire long identifier grapheme by grapheme.
    if text and (limit is None or limit > 0):
        kind, _ = _token_class(text)
        if kind is not TokenKind.OTHER:
            return (StringToken(kind, text, 0, len(text)),)
    tokens: list[StringToken] = []
    current_kind: TokenKind | None = None
    continuation: Callable[[str], bool] = _never_continue
    token_start = 0
    token_end = 0
    for match in _GRAPHEME_RE.finditer(text):
        grapheme = match.group()
        if current_kind is not None and continuation(grapheme):
            token_end = match.end()
            continue
        if current_kind is not None:
            tokens.append(
                StringToken(
                    current_kind,
                    text[token_start:token_end],
                    token_start,
                    token_end,
                )
            )
            if limit is not None and len(tokens) > limit:
                return None
        current_kind, continuation = _token_class(grapheme)
        token_start = match.start()
        token_end = match.end()
    if current_kind is not None:
        tokens.append(
            StringToken(
                current_kind,
                text[token_start:token_end],
                token_start,
                token_end,
            )
        )
    if limit is not None and len(tokens) > limit:
        return None
    return tuple(tokens)


def _token_class(text: str) -> tuple[TokenKind, Callable[[str], bool]]:
    if _IDENT_START_RE.fullmatch(text):
        return TokenKind.IDENT, _is_identifier_continuation
    if _NUMBER_RE.fullmatch(text):
        return TokenKind.NUMBER, _is_number_grapheme
    if _SPACE_RE.fullmatch(text):
        return TokenKind.SPACE, _is_space_grapheme
    if _PUNCT_RE.fullmatch(text):
        return TokenKind.PUNCT, _is_punctuation_grapheme
    return TokenKind.OTHER, _never_continue


def _is_identifier_continuation(text: str) -> bool:
    return _IDENT_CONTINUE_RE.fullmatch(text) is not None


def _is_number_grapheme(text: str) -> bool:
    return _NUMBER_RE.fullmatch(text) is not None


def _is_space_grapheme(text: str) -> bool:
    return _SPACE_RE.fullmatch(text) is not None


def _is_punctuation_grapheme(text: str) -> bool:
    return _PUNCT_RE.fullmatch(text) is not None


def _never_continue(_text: str) -> bool:
    return False


def classify_string_mode(old: str, new: str) -> StringMode:
    """Classify symmetrically using exact multiline and adaptive blob rules."""

    if "\r" in old or "\n" in old or "\r" in new or "\n" in new:
        return StringMode.MULTILINE
    if _is_blob_candidate(old) or _is_blob_candidate(new):
        return StringMode.BLOB
    return StringMode.INLINE


def build_string_diff(
    old: str,
    new: str,
    *,
    budgets: StringBudgets = DEFAULT_STRING_BUDGETS,
) -> StringDiff:
    """Build one view-neutral string analysis."""

    mode = classify_string_mode(old, new)
    if mode is StringMode.MULTILINE:
        return _build_multiline_diff(old, new, budgets)
    if mode is StringMode.BLOB:
        return _build_long_diff(old, new, budgets)
    short, fallback = _build_short_diff(old, new, budgets)
    if short is not None:
        return short
    result = _build_long_diff(old, new, budgets)
    return replace(result, fallback_reason=fallback)


def project_string_diff(
    analysis: StringDiff,
    view: View,
    escape_for_width: EscapeForWidth,
    *,
    budgets: StringBudgets = DEFAULT_STRING_BUDGETS,
) -> ProjectedStringDiff:
    """Apply only view context and escaped display-width choices."""

    if isinstance(analysis, ShortStringDiff):
        return analysis
    if isinstance(analysis, MultilineStringDiff):
        return _project_multiline(
            analysis,
            view,
            escape_for_width,
            budgets,
        )
    return _project_long(analysis, view, escape_for_width)


def excerpt_cells_for_view(view: View) -> int:
    return {
        View.SUMMARY: SUMMARY_EXCERPT_CELLS,
        View.REVIEW: REVIEW_EXCERPT_CELLS,
        View.FULL: FULL_EXCERPT_CELLS,
    }[view]


def display_width(text: str) -> int:
    """Measure deterministic cells with ambiguous width fixed to one."""

    width = wcswidth(text, ambiguous_width=1)
    return width if width >= 0 else sum(1 for _ in _GRAPHEME_RE.finditer(text))


def bounded_excerpt(
    text: str,
    max_cells: int = REVIEW_EXCERPT_CELLS,
    escape_for_width: EscapeForWidth | None = None,
    *,
    max_code_points: int = EXCERPT_CODE_POINT_LIMIT,
) -> Excerpt:
    """Bound cells and code points without splitting an extended grapheme.

    Display cells alone do not bound output: one cell can contain arbitrarily
    many combining marks. The code-point allowance includes the omission mark.
    An indivisible over-budget grapheme is omitted whole, never cut in half.
    """

    if max_cells < 0 or max_code_points < 0:
        raise ValueError("excerpt budgets must be non-negative")
    escaper = escape_for_width or _identity_text
    if not text:
        return Excerpt("", 0, 0, 0)
    if max_cells == 0 or max_code_points == 0:
        return Excerpt("", len(text), 0, len(text))
    if len(text) <= max_code_points and display_width(escaper(text)) <= max_cells:
        return Excerpt(text, 0, 0, len(text))
    if max_cells <= 1 or max_code_points <= 1:
        return Excerpt("…", len(text), 0, len(text))

    inner = max_cells - display_width("…")
    left_budget = inner // 2
    right_budget = inner - left_budget
    inner_code_points = max_code_points - 1
    left = _take_text_left(
        text,
        0,
        len(text),
        left_budget,
        escaper,
        max_code_points=inner_code_points // 2,
    )
    right = _take_text_right(
        text,
        0,
        len(text),
        right_budget,
        escaper,
        max_code_points=inner_code_points - inner_code_points // 2,
    )
    while left and right and left[-1].end > right[0].start:
        right = right[1:]
    rendered = (
        "".join(item.text for item in left) + "…" + "".join(item.text for item in right)
    )
    while display_width(escaper(rendered)) > max_cells and (left or right):
        if not right or (
            left
            and _grapheme_text_width(left, escaper)
            >= _grapheme_text_width(right, escaper)
        ):
            left = left[:-1]
        else:
            right = right[1:]
        rendered = (
            "".join(item.text for item in left)
            + "…"
            + "".join(item.text for item in right)
        )
    shown = "".join(item.text for item in left) + "".join(item.text for item in right)
    return Excerpt(rendered, len(text) - len(shown), 0, len(text))


def _build_short_diff(
    old: str,
    new: str,
    budgets: StringBudgets,
) -> tuple[ShortStringDiff | None, FallbackReason | None]:
    old_tokens = tokenize_string(old)
    new_tokens = tokenize_string(new)
    unit_count = len(old_tokens) + len(new_tokens)
    if unit_count > budgets.inline_units:
        return None, FallbackReason.INLINE_UNITS
    if len(old_tokens) * len(new_tokens) > budgets.inline_cells:
        return None, FallbackReason.INLINE_CELLS
    fragments = _build_fragments(old, new, old_tokens, new_tokens, budgets)
    return ShortStringDiff(fragments), None


def _build_fragments(
    old: str,
    new: str,
    old_tokens: Sequence[StringToken],
    new_tokens: Sequence[StringToken],
    budgets: StringBudgets,
) -> tuple[TextFragment, ...]:
    old_signatures = [token.signature for token in old_tokens]
    new_signatures = [token.signature for token in new_tokens]
    opcodes = _BoundedMatcher(old_signatures, new_signatures).get_opcodes()
    changed = [opcode for opcode in opcodes if opcode[0] != "equal"]
    micro_opcode = changed[0] if len(changed) == 1 else None
    fragments: list[TextFragment] = []

    for opcode in opcodes:
        tag, old_start, old_end, new_start, new_end = opcode
        old_range = _token_range(old_tokens, old_start, old_end, len(old))
        new_range = _token_range(new_tokens, new_start, new_end, len(new))
        old_text = old[old_range[0] : old_range[1]]
        new_text = new[new_range[0] : new_range[1]]
        if tag == "equal":
            fragments.append(
                TextFragment(
                    old_text,
                    FragmentKind.UNCHANGED,
                    *old_range,
                    *new_range,
                )
            )
        elif (
            opcode == micro_opcode
            and tag == "replace"
            and old_end - old_start == 1
            and new_end - new_start == 1
            and (
                micro := _microdiff_fragments(
                    old_tokens[old_start], new_tokens[new_start], budgets
                )
            )
        ):
            fragments.extend(micro)
        else:
            if old_text:
                fragments.append(
                    TextFragment(
                        old_text,
                        FragmentKind.REMOVED,
                        old_range[0],
                        old_range[1],
                    )
                )
            if new_text:
                fragments.append(
                    TextFragment(
                        new_text,
                        FragmentKind.ADDED,
                        None,
                        None,
                        new_range[0],
                        new_range[1],
                    )
                )
    return tuple(_merge_fragments(fragments))


def _token_range(
    tokens: Sequence[StringToken],
    start: int,
    end: int,
    text_length: int,
) -> tuple[int, int]:
    range_start = tokens[start].start if start < len(tokens) else text_length
    range_end = tokens[end - 1].end if end > start else range_start
    return range_start, range_end


def _microdiff_fragments(
    old_token: StringToken,
    new_token: StringToken,
    budgets: StringBudgets,
) -> list[TextFragment]:
    if old_token.kind is not new_token.kind or old_token.kind not in {
        TokenKind.IDENT,
        TokenKind.NUMBER,
    }:
        return []
    old_graphemes = split_graphemes(old_token.text)
    new_graphemes = split_graphemes(new_token.text)
    if (
        len(old_graphemes) > budgets.micro_graphemes
        or len(new_graphemes) > budgets.micro_graphemes
        or len(old_graphemes) * len(new_graphemes) > budgets.micro_cells
        or _shared_grapheme_affix(old_graphemes, new_graphemes) < MICRODIFF_SHARED_AFFIX
    ):
        return []
    matcher = _BoundedMatcher(
        [item.text for item in old_graphemes],
        [item.text for item in new_graphemes],
    )
    result: list[TextFragment] = []
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        old_range = _grapheme_range(
            old_graphemes,
            old_start,
            old_end,
            len(old_token.text),
        )
        new_range = _grapheme_range(
            new_graphemes,
            new_start,
            new_end,
            len(new_token.text),
        )
        old_absolute = (
            old_token.start + old_range[0],
            old_token.start + old_range[1],
        )
        new_absolute = (
            new_token.start + new_range[0],
            new_token.start + new_range[1],
        )
        if tag == "equal":
            result.append(
                TextFragment(
                    old_token.text[old_range[0] : old_range[1]],
                    FragmentKind.UNCHANGED,
                    *old_absolute,
                    *new_absolute,
                )
            )
        else:
            if old_range[0] != old_range[1]:
                result.append(
                    TextFragment(
                        old_token.text[old_range[0] : old_range[1]],
                        FragmentKind.REMOVED,
                        *old_absolute,
                    )
                )
            if new_range[0] != new_range[1]:
                result.append(
                    TextFragment(
                        new_token.text[new_range[0] : new_range[1]],
                        FragmentKind.ADDED,
                        None,
                        None,
                        *new_absolute,
                    )
                )
    return result


def _grapheme_range(
    graphemes: Sequence[Grapheme],
    start: int,
    end: int,
    text_length: int,
) -> tuple[int, int]:
    range_start = graphemes[start].start if start < len(graphemes) else text_length
    range_end = graphemes[end - 1].end if end > start else range_start
    return range_start, range_end


def _shared_grapheme_affix(
    old: Sequence[Grapheme],
    new: Sequence[Grapheme],
) -> int:
    prefix = 0
    while (
        prefix < len(old) and prefix < len(new) and old[prefix].text == new[prefix].text
    ):
        prefix += 1
    suffix = 0
    while (
        suffix < len(old) - prefix
        and suffix < len(new) - prefix
        and old[-1 - suffix].text == new[-1 - suffix].text
    ):
        suffix += 1
    return prefix + suffix


def _merge_fragments(fragments: Sequence[TextFragment]) -> list[TextFragment]:
    result: list[TextFragment] = []
    for fragment in fragments:
        if not fragment.text:
            continue
        if result and result[-1].kind is fragment.kind:
            previous = result[-1]
            result[-1] = TextFragment(
                previous.text + fragment.text,
                fragment.kind,
                previous.old_start,
                fragment.old_end if fragment.old_end is not None else previous.old_end,
                previous.new_start,
                fragment.new_end if fragment.new_end is not None else previous.new_end,
            )
        else:
            result.append(fragment)
    return result


def _build_multiline_diff(
    old: str,
    new: str,
    budgets: StringBudgets,
) -> MultilineStringDiff:
    old_count = _line_count(old)
    new_count = _line_count(new)
    too_long = len(old) + len(new) > budgets.multiline_code_points
    if too_long or old_count + new_count > budgets.multiline_lines:
        return MultilineStringDiff(
            old_count,
            new_count,
            len(old),
            len(new),
            _preview_from_text(old, new, old_count, new_count),
            None,
            None,
            FallbackReason.MULTILINE_CODE_POINTS
            if too_long
            else FallbackReason.MULTILINE_LINES,
        )

    old_lines = tuple(_logical_lines(old))
    new_lines = tuple(_logical_lines(new))
    ledger = _WorkLedger()
    opcodes, fallback = _patience_opcodes(
        old_lines,
        new_lines,
        ledger,
        budgets,
    )
    rows: list[LineRow] = []
    for tag, old_start, old_end, new_start, new_end in opcodes:
        if tag == "equal":
            rows.extend(
                LineRow(
                    LineKind.UNCHANGED,
                    line.text,
                    old_line=old_start + offset,
                    new_line=new_start + offset,
                )
                for offset, line in enumerate(old_lines[old_start:old_end])
            )
        elif tag == "delete":
            rows.extend(
                LineRow(
                    LineKind.REMOVED,
                    line.text,
                    old_line=old_start + offset,
                )
                for offset, line in enumerate(old_lines[old_start:old_end])
            )
        elif tag == "insert":
            rows.extend(
                LineRow(
                    LineKind.ADDED,
                    line.text,
                    new_line=new_start + offset,
                )
                for offset, line in enumerate(new_lines[new_start:new_end])
            )
        else:
            paired, pair_fallback = _pair_replacement_lines(
                old_lines[old_start:old_end],
                new_lines[new_start:new_end],
                ledger,
                budgets,
            )
            fallback = fallback or pair_fallback
            rows.extend(
                _replacement_rows(
                    old_lines,
                    new_lines,
                    old_start,
                    old_end,
                    new_start,
                    new_end,
                    paired,
                    budgets,
                )
            )
    return MultilineStringDiff(
        len(old_lines),
        len(new_lines),
        len(old),
        len(new),
        tuple(rows),
        old_lines,
        new_lines,
        fallback_reason=fallback,
        work=ledger.frozen(),
    )


def _line_count(text: str, start: int = 0, end: int | None = None) -> int:
    """Count CR, LF and CRLF without allocating a record for every line."""

    if end is None:
        end = len(text)
    endings = (
        text.count("\r", start, end)
        + text.count("\n", start, end)
        - text.count("\r\n", start, end)
    )
    return endings + int(end > start and text[end - 1] not in "\r\n")


def _line_preview(
    text: str, count: int, start: int, end: int
) -> tuple[LogicalLine, ...]:
    if count <= 4:
        return tuple(_logical_lines(text, start, end))
    # A trailing terminator belongs to the final line. The second earlier
    # terminator ends exactly where the last two logical lines start.
    breaks = (
        match.end()
        for match in _REVERSE_BREAK_RE.finditer(text, start, end)
        if match.end() < end
    )
    tail_start = next(islice(breaks, 1, 2))
    return (
        *islice(_logical_lines(text, start, end), 2),
        *_logical_lines(text, tail_start, end),
    )


def _logical_lines(
    text: str, start: int = 0, end: int | None = None
) -> Iterator[LogicalLine]:
    for match in _LINE_RE.finditer(text, start, end):
        raw = match.group()
        if raw.endswith("\r\n"):
            terminator = "\r\n"
        elif raw.endswith("\r"):
            terminator = "\r"
        elif raw.endswith("\n"):
            terminator = "\n"
        else:
            terminator = ""
        yield LogicalLine(
            raw[: len(raw) - len(terminator)] if terminator else raw,
            terminator,
            raw,
            match.start(),
            match.end(),
        )


def _patience_opcodes(
    old: Sequence[LogicalLine],
    new: Sequence[LogicalLine],
    ledger: _WorkLedger,
    budgets: StringBudgets,
) -> tuple[list[Opcode], FallbackReason | None]:
    tasks: list[_RangeTask | _EmitTask] = [_RangeTask(0, len(old), 0, len(new))]
    result: list[Opcode] = []
    fallback: FallbackReason | None = None

    while tasks:
        task = tasks.pop()
        if isinstance(task, _EmitTask):
            result.append(task.opcode)
            continue
        old_start, old_end = task.old_start, task.old_end
        new_start, new_end = task.new_start, task.new_end
        if old_start == old_end:
            if new_start != new_end:
                result.append(("insert", old_start, old_end, new_start, new_end))
            continue
        if new_start == new_end:
            result.append(("delete", old_start, old_end, new_start, new_end))
            continue

        prefix = 0
        while (
            old_start + prefix < old_end
            and new_start + prefix < new_end
            and old[old_start + prefix].text == new[new_start + prefix].text
        ):
            prefix += 1
        suffix = 0
        while (
            old_start + prefix < old_end - suffix
            and new_start + prefix < new_end - suffix
            and old[old_end - 1 - suffix].text == new[new_end - 1 - suffix].text
        ):
            suffix += 1

        middle_old_start = old_start + prefix
        middle_old_end = old_end - suffix
        middle_new_start = new_start + prefix
        middle_new_end = new_end - suffix
        pieces: list[_RangeTask | _EmitTask] = []
        if prefix:
            pieces.append(
                _EmitTask(
                    (
                        "equal",
                        old_start,
                        middle_old_start,
                        new_start,
                        middle_new_start,
                    )
                )
            )

        if middle_old_start != middle_old_end or middle_new_start != middle_new_end:
            visit_cost = (
                middle_old_end - middle_old_start + middle_new_end - middle_new_start
            )
            if ledger.patience_line_visits + visit_cost > budgets.patience_line_visits:
                fallback = fallback or FallbackReason.PATIENCE_WORK
                pieces.append(
                    _EmitTask(
                        (
                            "replace",
                            middle_old_start,
                            middle_old_end,
                            middle_new_start,
                            middle_new_end,
                        )
                    )
                )
            else:
                ledger.patience_line_visits += visit_cost
                anchors = _unique_line_anchors(
                    old,
                    new,
                    middle_old_start,
                    middle_old_end,
                    middle_new_start,
                    middle_new_end,
                )
                if anchors:
                    previous_old = middle_old_start
                    previous_new = middle_new_start
                    for old_anchor, new_anchor in anchors:
                        pieces.append(
                            _RangeTask(
                                previous_old,
                                old_anchor,
                                previous_new,
                                new_anchor,
                            )
                        )
                        pieces.append(
                            _EmitTask(
                                (
                                    "equal",
                                    old_anchor,
                                    old_anchor + 1,
                                    new_anchor,
                                    new_anchor + 1,
                                )
                            )
                        )
                        previous_old = old_anchor + 1
                        previous_new = new_anchor + 1
                    pieces.append(
                        _RangeTask(
                            previous_old,
                            middle_old_end,
                            previous_new,
                            middle_new_end,
                        )
                    )
                else:
                    old_size = middle_old_end - middle_old_start
                    new_size = middle_new_end - middle_new_start
                    cells = old_size * new_size
                    if (
                        ledger.small_gap_line_cells + cells
                        <= budgets.small_gap_line_cells
                    ):
                        ledger.small_gap_line_cells += cells
                        matcher = _BoundedMatcher(
                            [
                                line.text
                                for line in old[middle_old_start:middle_old_end]
                            ],
                            [
                                line.text
                                for line in new[middle_new_start:middle_new_end]
                            ],
                        )
                        for opcode in matcher.get_opcodes():
                            tag, a, b, c, d = opcode
                            pieces.append(
                                _EmitTask(
                                    (
                                        tag,
                                        middle_old_start + a,
                                        middle_old_start + b,
                                        middle_new_start + c,
                                        middle_new_start + d,
                                    )
                                )
                            )
                        if matcher.limited:
                            fallback = fallback or FallbackReason.MATCH_WORK
                    else:
                        fallback = fallback or FallbackReason.SMALL_GAP_CELLS
                        pieces.append(
                            _EmitTask(
                                (
                                    "replace",
                                    middle_old_start,
                                    middle_old_end,
                                    middle_new_start,
                                    middle_new_end,
                                )
                            )
                        )

        if suffix:
            pieces.append(
                _EmitTask(
                    (
                        "equal",
                        middle_old_end,
                        old_end,
                        middle_new_end,
                        new_end,
                    )
                )
            )
        tasks.extend(reversed(pieces))
    return _coalesce_opcodes(result), fallback


def _unique_line_anchors(
    old: Sequence[LogicalLine],
    new: Sequence[LogicalLine],
    old_start: int,
    old_end: int,
    new_start: int,
    new_end: int,
) -> tuple[tuple[int, int], ...]:
    old_counts = Counter(line.text for line in old[old_start:old_end])
    new_counts = Counter(line.text for line in new[new_start:new_end])
    old_positions = {
        old[index].text: index
        for index in range(old_start, old_end)
        if old_counts[old[index].text] == 1
    }
    candidates = [
        (old_positions[new[index].text], index)
        for index in range(new_start, new_end)
        if new_counts[new[index].text] == 1 and old_counts.get(new[index].text) == 1
    ]
    if not candidates:
        return ()

    old_values = sorted({old_index for old_index, _ in candidates})
    rank_by_old = {value: rank + 1 for rank, value in enumerate(old_values)}
    tree = [0] * (len(old_values) + 1)
    lis_from = [0] * len(candidates)
    for index in range(len(candidates) - 1, -1, -1):
        rank = len(old_values) - rank_by_old[candidates[index][0]] + 1
        lis_from[index] = 1 + _list_fenwick_query(tree, rank - 1)
        _list_fenwick_update(tree, rank, lis_from[index])
    remaining = max(lis_from)
    last_old = -1
    selected: list[tuple[int, int]] = []
    for index, candidate in enumerate(candidates):
        if candidate[0] <= last_old or lis_from[index] < remaining:
            continue
        selected.append(candidate)
        last_old = candidate[0]
        remaining -= 1
        if remaining == 0:
            break
    return tuple(selected)


def _list_fenwick_query(tree: list[int], index: int) -> int:
    result = 0
    while index > 0:
        result = max(result, tree[index])
        index -= index & -index
    return result


def _list_fenwick_update(tree: list[int], index: int, value: int) -> None:
    while index < len(tree):
        tree[index] = max(tree[index], value)
        index += index & -index


def _coalesce_opcodes(opcodes: Sequence[Opcode]) -> list[Opcode]:
    result: list[Opcode] = []
    for opcode in opcodes:
        if (
            result
            and result[-1][0] == opcode[0]
            and result[-1][2] == opcode[1]
            and result[-1][4] == opcode[3]
        ):
            previous = result[-1]
            result[-1] = (
                previous[0],
                previous[1],
                opcode[2],
                previous[3],
                opcode[4],
            )
        elif opcode[1] != opcode[2] or opcode[3] != opcode[4]:
            result.append(opcode)
    return result


@dataclass(frozen=True, slots=True)
class _LineCandidate:
    line: LogicalLine
    signatures: tuple[tuple[TokenKind, str], ...] = ()
    single_token_graphemes: int = 0


def _line_candidate(line: LogicalLine) -> _LineCandidate:
    """Compute admission costs once per line, before scoring any pairs."""

    if len(line.text) > SIMILARITY_LINE_CODE_POINT_LIMIT:
        return _LineCandidate(line)
    tokens = _tokenize_string_limited(line.body, SIMILARITY_LINE_UNIT_LIMIT)
    if not tokens:
        return _LineCandidate(line)
    count = 0
    if len(tokens) == 1:
        count = (
            len(line.body)
            if line.body.isascii()
            else sum(1 for _ in _GRAPHEME_RE.finditer(line.body))
        )
    return _LineCandidate(line, tuple(token.signature for token in tokens), count)


def _pair_replacement_lines(
    old: Sequence[LogicalLine],
    new: Sequence[LogicalLine],
    ledger: _WorkLedger,
    budgets: StringBudgets,
) -> tuple[tuple[tuple[int, int], ...], FallbackReason | None]:
    cells = len(old) * len(new)
    if ledger.similar_line_pair_cells + cells > budgets.similar_line_pair_cells:
        return (), FallbackReason.PAIRING_CELLS
    ledger.similar_line_pair_cells += cells
    if not old or not new:
        return (), None

    old_candidates = [_line_candidate(line) for line in old]
    new_candidates = [_line_candidate(line) for line in new]
    scores = [0] * cells
    for old_index, old_candidate in enumerate(old_candidates):
        for new_index, new_candidate in enumerate(new_candidates):
            score, cost = _line_similarity_score(
                old_candidate,
                new_candidate,
                budgets.similarity_matcher_cells - ledger.similarity_matcher_cells,
            )
            # A declined block still spent work on earlier candidates.
            ledger.similarity_matcher_cells += cost
            if score is None:
                return (), FallbackReason.SIMILARITY_CELLS
            if score >= SIMILARITY_SCORE_THRESHOLD:
                scores[old_index * len(new) + new_index] = score

    width = len(new) + 1
    size = (len(old) + 1) * width
    best_score = [0] * size
    best_count = [0] * size
    choice = bytearray(size)
    for old_index in range(len(old) - 1, -1, -1):
        for new_index in range(len(new) - 1, -1, -1):
            cell = old_index * width + new_index
            skip_old = (old_index + 1) * width + new_index
            skip_new = old_index * width + new_index + 1
            score_value = best_score[skip_old]
            count_value = best_count[skip_old]
            choice[cell] = 3
            if (best_score[skip_new], best_count[skip_new]) >= (
                score_value,
                count_value,
            ):
                score_value = best_score[skip_new]
                count_value = best_count[skip_new]
                choice[cell] = 2
            pair_score = scores[old_index * len(new) + new_index]
            if pair_score:
                diagonal = (old_index + 1) * width + new_index + 1
                pair_value = (
                    pair_score + best_score[diagonal],
                    1 + best_count[diagonal],
                )
                if pair_value >= (score_value, count_value):
                    score_value, count_value = pair_value
                    choice[cell] = 1
            best_score[cell] = score_value
            best_count[cell] = count_value

    pairs: list[tuple[int, int]] = []
    old_index = 0
    new_index = 0
    while old_index < len(old) and new_index < len(new):
        selected = choice[old_index * width + new_index]
        if selected == 1:
            pairs.append((old_index, new_index))
            old_index += 1
            new_index += 1
        elif selected == 2:
            new_index += 1
        else:
            old_index += 1
    return tuple(pairs), None


def _line_similarity_score(
    old_candidate: _LineCandidate,
    new_candidate: _LineCandidate,
    remaining_cells: int,
) -> tuple[int | None, int]:
    """Return score and work done. A missing score means a matcher was denied."""

    old, new = old_candidate.line, new_candidate.line
    if old.body == new.body and old.terminator != new.terminator:
        return 1_000, 0
    old_signature, new_signature = old_candidate.signatures, new_candidate.signatures
    if not old_signature or not new_signature:
        return 0, 0
    if min(len(old.text), len(new.text)) * 4 < max(len(old.text), len(new.text), 1):
        return 0, 0

    cost = len(old_signature) * len(new_signature)
    if cost > remaining_cells:
        return None, 0
    blocks = _BoundedMatcher(old_signature, new_signature).get_matching_blocks()
    matches = sum(block.size for block in blocks)
    has_content_match = any(
        old_signature[block.a + offset][0] not in {TokenKind.SPACE, TokenKind.PUNCT}
        for block in blocks
        for offset in range(block.size)
    )
    denominator = len(old_signature) + len(new_signature)
    score = 2 * matches * 1_000 // denominator
    if score and has_content_match:
        return score, cost
    grapheme_cost = (
        old_candidate.single_token_graphemes * new_candidate.single_token_graphemes
    )
    if not grapheme_cost or grapheme_cost > MICRODIFF_CELL_LIMIT:
        return 0, cost
    if cost + grapheme_cost > remaining_cells:
        return None, cost

    # A shared line ending supplies no evidence about the contents. For an
    # ASCII line body, each code point is already a complete grapheme.
    old_graphemes = old.body if old.body.isascii() else _GRAPHEME_RE.findall(old.body)
    new_graphemes = new.body if new.body.isascii() else _GRAPHEME_RE.findall(new.body)
    matches = sum(
        block.size
        for block in _BoundedMatcher(old_graphemes, new_graphemes).get_matching_blocks()
    )
    denominator = len(old_graphemes) + len(new_graphemes)
    return 2 * matches * 1_000 // denominator, cost + grapheme_cost


def _replacement_rows(
    old_lines: Sequence[LogicalLine],
    new_lines: Sequence[LogicalLine],
    old_start: int,
    old_end: int,
    new_start: int,
    new_end: int,
    pairs: Sequence[tuple[int, int]],
    budgets: StringBudgets,
) -> list[LineRow]:
    result: list[LineRow] = []
    old_offset = 0
    new_offset = 0
    old_window = old_lines[old_start:old_end]
    new_window = new_lines[new_start:new_end]
    for paired_old, paired_new in pairs:
        while old_offset < paired_old:
            line = old_window[old_offset]
            result.append(
                LineRow(
                    LineKind.REMOVED,
                    line.text,
                    old_line=old_start + old_offset,
                )
            )
            old_offset += 1
        while new_offset < paired_new:
            line = new_window[new_offset]
            result.append(
                LineRow(
                    LineKind.ADDED,
                    line.text,
                    new_line=new_start + new_offset,
                )
            )
            new_offset += 1
        fragments = _paired_line_fragments(
            old_window[paired_old],
            new_window[paired_new],
            budgets,
        )
        result.append(
            LineRow(
                LineKind.REMOVED,
                old_window[paired_old].text,
                fragments=tuple(
                    fragment
                    for fragment in fragments
                    if fragment.kind is not FragmentKind.ADDED
                ),
                old_line=old_start + paired_old,
            )
        )
        result.append(
            LineRow(
                LineKind.ADDED,
                new_window[paired_new].text,
                fragments=tuple(
                    fragment
                    for fragment in fragments
                    if fragment.kind is not FragmentKind.REMOVED
                ),
                new_line=new_start + paired_new,
            )
        )
        old_offset = paired_old + 1
        new_offset = paired_new + 1
    while old_offset < len(old_window):
        line = old_window[old_offset]
        result.append(
            LineRow(
                LineKind.REMOVED,
                line.text,
                old_line=old_start + old_offset,
            )
        )
        old_offset += 1
    while new_offset < len(new_window):
        line = new_window[new_offset]
        result.append(
            LineRow(
                LineKind.ADDED,
                line.text,
                new_line=new_start + new_offset,
            )
        )
        new_offset += 1
    return result


def _paired_line_fragments(
    old: LogicalLine,
    new: LogicalLine,
    budgets: StringBudgets,
) -> tuple[TextFragment, ...]:
    if old.body != new.body or old.terminator == new.terminator:
        short, _ = _build_short_diff(old.text, new.text, budgets)
        return short.fragments if short is not None else ()

    body_end = len(old.body)
    fragments: list[TextFragment] = []
    if old.body:
        fragments.append(
            TextFragment(
                old.body,
                FragmentKind.UNCHANGED,
                0,
                body_end,
                0,
                body_end,
            )
        )
    if old.terminator:
        fragments.append(
            TextFragment(
                old.terminator,
                FragmentKind.REMOVED,
                body_end,
                len(old.text),
            )
        )
    if new.terminator:
        fragments.append(
            TextFragment(
                new.terminator,
                FragmentKind.ADDED,
                None,
                None,
                body_end,
                len(new.text),
            )
        )
    return tuple(fragments)


def _project_multiline(
    analysis: MultilineStringDiff,
    view: View,
    escape_for_width: EscapeForWidth,
    budgets: StringBudgets,
) -> MultilineStringDiff:
    rows: Sequence[LineRow] = analysis.rows
    if not analysis.is_preview and view is not View.FULL:
        rows = _select_line_context(rows, view)

    excerpt_cells = excerpt_cells_for_view(view)
    projected, limit_reason = _project_multiline_rows(
        rows,
        excerpt_cells,
        escape_for_width,
        budgets,
        enforce_limits=not analysis.is_preview,
    )

    fallback = analysis.fallback_reason
    if limit_reason is not None:
        fallback = limit_reason
        assert analysis.old_lines is not None and analysis.new_lines is not None
        coarse_rows = _preview_from_lines(analysis.old_lines, analysis.new_lines)
        projected, _unused = _project_multiline_rows(
            coarse_rows,
            excerpt_cells,
            escape_for_width,
            budgets,
            enforce_limits=False,
        )
    return replace(
        analysis,
        rows=tuple(projected),
        fallback_reason=fallback,
    )


def _project_multiline_rows(
    rows: Sequence[LineRow],
    excerpt_cells: int,
    escape_for_width: EscapeForWidth,
    budgets: StringBudgets,
    *,
    enforce_limits: bool = True,
) -> tuple[list[LineRow], FallbackReason | None]:
    if enforce_limits and len(rows) > budgets.detail_rows:
        return [], FallbackReason.DETAIL_ROWS
    projected: list[LineRow] = []
    used_cells = 0
    # A replacement can be one paired row on each side or an entire block
    # of removals followed by additions. Look back only within that block.
    pending: deque[int] = deque()
    for index, row in enumerate(rows):
        source = None
        if row.kind is LineKind.REMOVED:
            if row.fragments or (index and rows[index - 1].kind is LineKind.ADDED):
                pending.clear()
            pending.append(index)
        elif row.kind is LineKind.ADDED and pending:
            source = pending.popleft()
        elif row.kind in {LineKind.UNCHANGED, LineKind.OMITTED}:
            pending.clear()
        if row.kind in {
            LineKind.OMITTED,
            LineKind.REMOVED_OMITTED,
            LineKind.ADDED_OMITTED,
        }:
            clipped = row
            row_cells = 32
        else:
            excerpt = bounded_excerpt(row.text, excerpt_cells, escape_for_width)
            clipped = replace(
                row,
                text=excerpt.text,
                fragments=() if excerpt.omitted else row.fragments,
                omitted_code_points=excerpt.omitted,
            )
            if (
                source is not None
                and excerpt.omitted
                and projected[source].omitted_code_points
                and projected[source].text == clipped.text
                and rows[source].text != row.text
            ):
                # Equal edge previews can hide the entire edit. Center both
                # windows on the first differing grapheme in the source lines.
                previous = rows[source]
                offset = _common_grapheme_prefix(previous.text, row.text)
                used_cells -= display_width(escape_for_width(projected[source].text))
                projected[source] = _focused_line(
                    previous, offset, excerpt_cells, escape_for_width
                )
                clipped = _focused_line(row, offset, excerpt_cells, escape_for_width)
                used_cells += display_width(escape_for_width(projected[source].text))
            row_cells = display_width(escape_for_width(clipped.text))
        if enforce_limits and used_cells + row_cells > budgets.detail_display_cells:
            return projected, FallbackReason.DETAIL_CELLS
        projected.append(clipped)
        used_cells += row_cells
    return projected, None


def _focused_line(
    row: LineRow,
    offset: int,
    width: int,
    escape_for_width: EscapeForWidth,
) -> LineRow:
    window = _hunk_excerpt(
        row.text,
        0,
        offset,
        offset,
        len(row.text),
        width,
        escape_for_width,
        mark_edges=True,
    )
    return replace(
        row,
        text=window.text,
        fragments=(),
        omitted_code_points=len(row.text) - (window.source_end - window.source_start),
    )


def _select_line_context(
    rows: Sequence[LineRow],
    view: View,
) -> list[LineRow]:
    if view is View.FULL:
        return list(rows)
    context = SUMMARY_CONTEXT_LINES if view is View.SUMMARY else REVIEW_CONTEXT_LINES
    result: list[LineRow] = []
    index = 0
    while index < len(rows):
        if rows[index].kind is not LineKind.UNCHANGED:
            result.append(rows[index])
            index += 1
            continue
        end = index
        while end < len(rows) and rows[end].kind is LineKind.UNCHANGED:
            end += 1
        run = rows[index:end]
        before = index > 0
        after = end < len(rows)
        if before and after:
            first = run[:context]
            remaining_context = len(run) - len(first)
            keep_at_end = min(context, remaining_context)
            last = run[-keep_at_end:] if keep_at_end else ()
        elif before:
            first = run[:context]
            last = ()
        elif after:
            first = ()
            last = run[-context:]
        else:
            first = run[:context]
            last = ()
        kept = len(first) + len(last)
        result.extend(first)
        if len(run) > kept:
            result.append(LineRow(LineKind.OMITTED, count=len(run) - kept))
        result.extend(last)
        index = end
    return result


def _at_line_start(text: str, offset: int) -> bool:
    return offset == 0 or (
        text[offset - 1] in "\r\n" and text[offset - 1 : offset + 1] != "\r\n"
    )


def _preview_from_text(
    old: str, new: str, old_count: int, new_count: int
) -> tuple[LineRow, ...]:
    """Trim complete equal lines before sampling an over-budget input."""

    common = _common_prefix_without_split_crlf(old, new)
    start = max(old.rfind("\r", 0, common), old.rfind("\n", 0, common)) + 1
    suffix = _common_text_edge(old, new, min(len(old), len(new)) - start, from_end=True)
    # An equal suffix can start inside a line, including inside CRLF. Drop
    # that partial line from the suffix so it stays visible on both sides.
    if suffix and not (
        _at_line_start(old, len(old) - suffix)
        and _at_line_start(new, len(new) - suffix)
    ):
        partial = _LINE_RE.match(old, len(old) - suffix)
        assert partial is not None
        suffix = len(old) - partial.end()
    before = _line_count(old, 0, start)
    after = _line_count(old, len(old) - suffix)
    old_size, new_size = old_count - before - after, new_count - before - after
    return _coarse_preview_rows(
        LineRow(LineKind.OMITTED, count=before, omitted_code_points=start),
        LineRow(LineKind.OMITTED, count=after, omitted_code_points=suffix),
        _line_preview(old, old_size, start, len(old) - suffix),
        old_size,
        _line_preview(new, new_size, start, len(new) - suffix),
        new_size,
    )


def _preview_from_lines(
    old: Sequence[LogicalLine], new: Sequence[LogicalLine]
) -> tuple[LineRow, ...]:
    """Apply the same preview to an admitted input that exceeds a display cap."""

    limit = min(len(old), len(new))
    before = 0
    while before < limit and old[before].text == new[before].text:
        before += 1
    after = 0
    while after < limit - before and old[-1 - after].text == new[-1 - after].text:
        after += 1
    prefix = old[before - 1].end if before else 0
    suffix = old[-1].end - old[-after].start if after else 0

    def edges(lines: Sequence[LogicalLine]) -> Sequence[LogicalLine]:
        stop = len(lines) - after
        if stop - before <= 4:
            return lines[before:stop]
        return (*lines[before : before + 2], *lines[stop - 2 : stop])

    return _coarse_preview_rows(
        LineRow(LineKind.OMITTED, count=before, omitted_code_points=prefix),
        LineRow(LineKind.OMITTED, count=after, omitted_code_points=suffix),
        edges(old),
        len(old) - before - after,
        edges(new),
        len(new) - before - after,
    )


def _coarse_preview_rows(
    before: LineRow,
    after: LineRow,
    old_preview: Sequence[LogicalLine],
    old_size: int,
    new_preview: Sequence[LogicalLine],
    new_size: int,
) -> tuple[LineRow, ...]:
    result: list[LineRow] = []
    if before.count:
        result.append(before)
    for lines, count, kind, omission in (
        (old_preview, old_size, LineKind.REMOVED, LineKind.REMOVED_OMITTED),
        (new_preview, new_size, LineKind.ADDED, LineKind.ADDED_OMITTED),
    ):
        for index, line in enumerate(lines):
            if index == 2 and count > len(lines):
                result.append(
                    LineRow(
                        omission,
                        count=count - len(lines),
                        omitted_code_points=line.start - lines[index - 1].end,
                    )
                )
            result.append(LineRow(kind, line.text))
    if after.count:
        result.append(after)
    return tuple(result)


def _build_long_diff(
    old: str,
    new: str,
    budgets: StringBudgets,
) -> LongStringDiff:
    prefix = _common_grapheme_prefix(old, new)
    suffix = _common_grapheme_suffix(old, new, prefix)
    old_end = len(old) - suffix if suffix else len(old)
    new_end = len(new) - suffix if suffix else len(new)
    interior_size = (old_end - prefix) + (new_end - prefix)
    if interior_size > budgets.blob_interior_code_points:
        return _coarse_long(
            old,
            new,
            prefix,
            suffix,
            FallbackReason.BLOB_CODE_POINTS,
        )

    old_middle = old[prefix:old_end]
    new_middle = new[prefix:new_end]
    old_units = _blob_units(old_middle, budgets.blob_units)
    if old_units is None:
        return _coarse_long(
            old,
            new,
            prefix,
            suffix,
            FallbackReason.BLOB_UNITS,
        )
    new_units = _blob_units(new_middle, budgets.blob_units - len(old_units))
    if new_units is None:
        return _coarse_long(
            old,
            new,
            prefix,
            suffix,
            FallbackReason.BLOB_UNITS,
        )
    unit_count = len(old_units) + len(new_units)
    cells = len(old_units) * len(new_units)
    if cells > budgets.blob_cells:
        return _coarse_long(
            old,
            new,
            prefix,
            suffix,
            FallbackReason.BLOB_CELLS,
            unit_count,
            cells,
        )

    matcher = _BoundedMatcher(
        [unit.signature for unit in old_units],
        [unit.signature for unit in new_units],
    )
    opcodes = matcher.get_opcodes()
    if len(opcodes) > budgets.blob_opcodes:
        return _coarse_long(
            old,
            new,
            prefix,
            suffix,
            FallbackReason.BLOB_OPCODES,
            unit_count,
            cells,
            len(opcodes),
        )
    groups = _blob_change_groups(
        old_middle,
        new_middle,
        old_units,
        new_units,
        opcodes,
    )
    if len(groups) > budgets.blob_hunks:
        return _coarse_long(
            old,
            new,
            prefix,
            suffix,
            FallbackReason.BLOB_HUNKS,
            unit_count,
            cells,
            len(opcodes),
        )
    hunks = tuple(
        LongStringHunk(
            prefix + old_start,
            prefix + old_stop,
            prefix + new_start,
            prefix + new_stop,
        )
        for old_start, old_stop, new_start, new_stop in groups
    )
    return LongStringDiff(
        old,
        new,
        len(old),
        len(new),
        prefix,
        suffix,
        hunks,
        fallback_reason=FallbackReason.MATCH_WORK if matcher.limited else None,
        work=StringWorkCounters(
            blob_units=unit_count,
            blob_matcher_cells=cells,
            blob_opcodes=len(opcodes),
        ),
    )


def _coarse_long(
    old: str,
    new: str,
    prefix: int,
    suffix: int,
    reason: FallbackReason,
    units: int = 0,
    cells: int = 0,
    opcodes: int = 0,
) -> LongStringDiff:
    old_end = len(old) - suffix if suffix else len(old)
    new_end = len(new) - suffix if suffix else len(new)
    return LongStringDiff(
        old,
        new,
        len(old),
        len(new),
        prefix,
        suffix,
        (LongStringHunk(prefix, old_end, prefix, new_end),),
        reason,
        StringWorkCounters(
            blob_units=units,
            blob_matcher_cells=cells,
            blob_opcodes=opcodes,
        ),
    )


def _blob_units(text: str, limit: int) -> list[_Unit] | None:
    if limit == 0 and text:
        return None
    tokens = _tokenize_string_limited(text, limit)
    if tokens is None:
        return None
    if len(tokens) == 1 and tokens[0].kind in {TokenKind.IDENT, TokenKind.NUMBER}:
        units: list[_Unit] = []
        for match in _GRAPHEME_RE.finditer(text):
            if len(units) >= limit:
                return None
            units.append(_Unit(match.group(), match.start(), match.end()))
        return units
    return [_Unit(token.signature, token.start, token.end) for token in tokens]


def _blob_change_groups(
    old_text: str,
    new_text: str,
    old_units: Sequence[_Unit],
    new_units: Sequence[_Unit],
    opcodes: Sequence[Opcode],
) -> list[tuple[int, int, int, int]]:
    groups: list[tuple[int, int, int, int]] = []
    for tag, old_start, old_end, new_start, new_end in opcodes:
        if tag == "equal":
            continue
        group = (
            _unit_boundary(old_units, old_start, len(old_text)),
            _unit_boundary(old_units, old_end, len(old_text)),
            _unit_boundary(new_units, new_start, len(new_text)),
            _unit_boundary(new_units, new_end, len(new_text)),
        )
        if groups:
            previous = groups[-1]
            old_gap = old_text[previous[1] : group[0]]
            new_gap = new_text[previous[3] : group[2]]
            if (
                display_width(old_gap) <= BLOB_MERGE_GAP_CELLS
                and display_width(new_gap) <= BLOB_MERGE_GAP_CELLS
            ):
                groups[-1] = (
                    previous[0],
                    group[1],
                    previous[2],
                    group[3],
                )
                continue
        groups.append(group)
    return groups


def _unit_boundary(
    units: Sequence[_Unit],
    index: int,
    text_length: int,
) -> int:
    return units[index].start if index < len(units) else text_length


def _common_text_edge(old: str, new: str, limit: int, *, from_end: bool) -> int:
    """Skip equal blocks and halve the first unequal block down to one code point."""

    first = -1 if from_end else 0
    if not limit or old[first] != new[first]:
        return 0
    matched = 0
    size = min(limit, _TEXT_SCAN_BLOCK)
    while size:
        old_start = len(old) - matched - size if from_end else matched
        new_start = len(new) - matched - size if from_end else matched
        if old.startswith(new[new_start : new_start + size], old_start):
            matched += size
            size = min(size, limit - matched)
        else:
            size //= 2
    return matched


def _common_prefix_without_split_crlf(old: str, new: str) -> int:
    prefix = _common_text_edge(old, new, min(len(old), len(new)), from_end=False)
    if prefix and (
        old[prefix - 1 : prefix + 1] == "\r\n" or new[prefix - 1 : prefix + 1] == "\r\n"
    ):
        prefix -= 1
    return prefix


def _common_grapheme_prefix(old: str, new: str) -> int:
    if old.isascii() and new.isascii():
        return _common_prefix_without_split_crlf(old, new)
    prefix = 0
    for old_match, new_match in zip(
        _GRAPHEME_RE.finditer(old),
        _GRAPHEME_RE.finditer(new),
        strict=False,
    ):
        if old_match.group() != new_match.group():
            break
        prefix = old_match.end()
    return prefix


def _common_grapheme_suffix(old: str, new: str, prefix: int) -> int:
    limit = min(len(old), len(new)) - prefix
    if old.isascii() and new.isascii():
        # Blob strings have no line terminators, so CRLF cannot join two bytes.
        return _common_text_edge(old, new, limit, from_end=True)
    if not limit or old[-1] != new[-1]:
        return 0
    old_count = sum(1 for _match in _GRAPHEME_RE.finditer(old, prefix))
    new_count = sum(1 for _match in _GRAPHEME_RE.finditer(new, prefix))
    aligned_count = min(old_count, new_count)
    old_matches = _GRAPHEME_RE.finditer(old, prefix)
    new_matches = _GRAPHEME_RE.finditer(new, prefix)
    for _index in range(old_count - aligned_count):
        next(old_matches)
    for _index in range(new_count - aligned_count):
        next(new_matches)

    suffix = 0
    for old_match, new_match in zip(old_matches, new_matches, strict=True):
        if old_match.group() != new_match.group():
            suffix = 0
        else:
            suffix += old_match.end() - old_match.start()
    return suffix


def _project_long(
    analysis: LongStringDiff,
    view: View,
    escape_for_width: EscapeForWidth,
) -> ProjectedLongStringDiff:
    width = excerpt_cells_for_view(view)
    old_partitions = [
        _grapheme_partition(
            analysis.old_text,
            previous.old_end,
            current.old_start,
        )
        for previous, current in zip(analysis.hunks, analysis.hunks[1:], strict=False)
    ]
    new_partitions = [
        _grapheme_partition(
            analysis.new_text,
            previous.new_end,
            current.new_start,
        )
        for previous, current in zip(analysis.hunks, analysis.hunks[1:], strict=False)
    ]
    hunks: list[ProjectedLongStringHunk] = []
    for index, hunk in enumerate(analysis.hunks):
        old_lower = old_partitions[index - 1] if index > 0 else 0
        new_lower = new_partitions[index - 1] if index > 0 else 0
        old_upper = (
            analysis.old_length
            if index + 1 == len(analysis.hunks)
            else old_partitions[index]
        )
        new_upper = (
            analysis.new_length
            if index + 1 == len(analysis.hunks)
            else new_partitions[index]
        )
        old_excerpt = _hunk_excerpt(
            analysis.old_text,
            old_lower,
            hunk.old_start,
            hunk.old_end,
            old_upper,
            width,
            escape_for_width,
        )
        new_excerpt = _hunk_excerpt(
            analysis.new_text,
            new_lower,
            hunk.new_start,
            hunk.new_end,
            new_upper,
            width,
            escape_for_width,
        )
        if old_excerpt.text == new_excerpt.text:
            # Context can mask an insertion in a repeated run. Return the
            # context to the surrounding gaps and show just the edit.
            old_excerpt = _without_context(old_excerpt, hunk.old_start, hunk.old_end)
            new_excerpt = _without_context(new_excerpt, hunk.new_start, hunk.new_end)
        hunks.append(
            ProjectedLongStringHunk(
                hunk.old_start,
                hunk.old_end,
                hunk.new_start,
                hunk.new_end,
                old_excerpt,
                new_excerpt,
            )
        )
    return ProjectedLongStringDiff(
        analysis.old_length,
        analysis.new_length,
        analysis.omitted_before,
        analysis.omitted_after,
        tuple(hunks),
        analysis.fallback_reason,
        analysis.work,
    )


def _without_context(excerpt: Excerpt, start: int, end: int) -> Excerpt:
    if excerpt.omitted:
        return excerpt  # An over-budget change already has no context.
    offset = start - excerpt.source_start
    return Excerpt(excerpt.text[offset : offset + end - start], 0, start, end)


def _grapheme_partition(text: str, start: int, end: int) -> int:
    """Choose a midpoint-like boundary without bisecting a grapheme."""

    target = (start + end) // 2
    if target <= start:
        return start
    if target >= end:
        return end
    for match in _GRAPHEME_RE.finditer(text, start, end):
        if match.end() < target:
            continue
        before = match.start()
        after = match.end()
        return before if target - before <= after - target else after
    return end


def _hunk_excerpt(
    text: str,
    lower: int,
    start: int,
    end: int,
    upper: int,
    width: int,
    escape_for_width: EscapeForWidth,
    *,
    mark_edges: bool = False,
) -> Excerpt:
    changed = text[start:end]
    changed_excerpt = bounded_excerpt(changed, width, escape_for_width)
    if changed_excerpt.omitted:
        return replace(
            changed_excerpt,
            source_start=start,
            source_end=end,
        )
    changed_width = display_width(escape_for_width(changed))
    reserved = 2 if mark_edges else 0
    remaining = max(width - changed_width - reserved, 0)
    left_budget = remaining // 2
    right_budget = remaining - left_budget
    remaining_code_points = EXCERPT_CODE_POINT_LIMIT - len(changed) - reserved
    left = list(
        _take_text_right(
            text,
            lower,
            start,
            left_budget,
            escape_for_width,
            max_code_points=remaining_code_points // 2,
        )
    )
    right = list(
        _take_text_left(
            text,
            end,
            upper,
            right_budget,
            escape_for_width,
            max_code_points=remaining_code_points - remaining_code_points // 2,
        )
    )
    while True:
        source_start = left[0].start if left else start
        source_end = right[-1].end if right else end
        candidate = text[source_start:source_end]
        if mark_edges:
            # A leading mark may combine with the ellipsis. Measure together.
            if source_start > lower:
                candidate = "…" + candidate
            if source_end < upper:
                candidate += "…"
        if not (left or right) or display_width(escape_for_width(candidate)) <= width:
            return Excerpt(candidate, 0, source_start, source_end)
        if not right or (
            left
            and _grapheme_text_width(left, escape_for_width)
            >= _grapheme_text_width(right, escape_for_width)
        ):
            left = left[1:]
        else:
            right = right[:-1]


def _take_text_left(
    text: str,
    start: int,
    end: int,
    max_cells: int,
    escape_for_width: EscapeForWidth,
    *,
    max_code_points: int = EXCERPT_CODE_POINT_LIMIT,
) -> tuple[Grapheme, ...]:
    if max_cells <= 0 or max_code_points <= 0:
        return ()
    chosen: list[Grapheme] = []
    used = 0
    used_code_points = 0
    for match in _GRAPHEME_RE.finditer(text, start, end):
        size = match.end() - match.start()
        if used_code_points + size > max_code_points:
            break
        item = Grapheme(match.group(), match.start(), match.end())
        width = display_width(escape_for_width(item.text))
        if chosen and used + width > max_cells:
            break
        if not chosen and width > max_cells and max_cells > 0:
            chosen.append(item)
            break
        chosen.append(item)
        used += width
        used_code_points += size
    return tuple(chosen)


def _take_text_right(
    text: str,
    start: int,
    end: int,
    max_cells: int,
    escape_for_width: EscapeForWidth,
    *,
    max_code_points: int = EXCERPT_CODE_POINT_LIMIT,
) -> tuple[Grapheme, ...]:
    if max_cells <= 0 or max_code_points <= 0:
        return ()
    chosen: deque[tuple[Grapheme, int]] = deque()
    used = 0
    # Earlier graphemes cannot belong to a contiguous suffix. Keep forward
    # segmentation for Unicode (flag boundaries depend on preceding letters).
    # ASCII has just one multi-code-point grapheme, CRLF.
    earliest = end - max_code_points
    if text.isascii() and earliest > start:
        start = earliest + int(text[earliest - 1 : earliest + 1] == "\r\n")
    for match in _GRAPHEME_RE.finditer(text, start, end):
        if match.start() < earliest:
            continue
        item = Grapheme(match.group(), match.start(), match.end())
        width = display_width(escape_for_width(item.text))
        chosen.append((item, width))
        used += width
        while len(chosen) > 1 and used > max_cells:
            _removed, removed_width = chosen.popleft()
            used -= removed_width
    return tuple(item for item, _width in chosen)


def _grapheme_text_width(
    graphemes: Sequence[Grapheme],
    escape_for_width: EscapeForWidth,
) -> int:
    return display_width(escape_for_width("".join(item.text for item in graphemes)))


def _is_blob_candidate(text: str) -> bool:
    if len(text) < BLOB_OPAQUE_RUN_LIMIT:
        return False
    if len(text) >= BLOB_HARD_CODE_POINT_LIMIT:
        return True
    whitespace = sum(character.isspace() for character in text)
    separators = sum(character in _BLOB_SEPARATORS for character in text)
    if (
        len(text) >= BLOB_DENSE_CODE_POINT_LIMIT
        and whitespace <= len(text) // 20
        and separators >= 3
    ):
        return True
    longest = 0
    current = 0
    for character in text:
        if character.isspace():
            longest = max(longest, current)
            current = 0
        else:
            current += 1
    return max(longest, current) >= BLOB_OPAQUE_RUN_LIMIT


def _identity_text(text: str) -> str:
    return text
