"""View projection and annotated JSON-shaped review layout."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import islice

from .model import (
    ArrayEntry,
    DiffNode,
    DiffStatus,
    JsonNumber,
    JsonPath,
    JsonValue,
    MatchKind,
    ObjectMember,
    StyledSpan,
    StyleRole,
    View,
    json_kind,
)
from .strings import (
    BLOB_HARD_CODE_POINT_LIMIT,
    FragmentKind,
    LineKind,
    LineRow,
    MultilineStringDiff,
    ProjectedLongStringDiff,
    ShortStringDiff,
    StringMode,
    TextFragment,
    bounded_excerpt,
    build_string_diff,
    classify_string_mode,
    display_width,
    excerpt_cells_for_view,
    project_string_diff,
)
from .terminal import requires_visible_escape

SUBTREE_SUMMARY_THRESHOLD = 8
SUMMARY_PREVIEW_CHILDREN = 2
SUMMARY_PREVIEW_ROW_LIMIT = 12
SUMMARY_PREVIEW_CELL_LIMIT = 1_024

_LF = StyledSpan("\n")
_RAW_STYLE = {
    DiffStatus.UNCHANGED: ("  ", StyleRole.DEFAULT),
    DiffStatus.ADDED: ("+ ", StyleRole.ADDED),
    DiffStatus.REMOVED: ("- ", StyleRole.REMOVED),
}
_LINE_STYLE = {
    LineKind.UNCHANGED: ("  ", StyleRole.DEFAULT),
    LineKind.REMOVED: ("- ", StyleRole.REMOVED),
    LineKind.ADDED: ("+ ", StyleRole.ADDED),
}


@dataclass(slots=True)
class _Line:
    spans: list[StyledSpan]

    def add_comma(self) -> None:
        self.spans.append(StyledSpan(",", self.spans[-1].role))


@dataclass(frozen=True, slots=True)
class _Omission:
    count: int


def render_diff(node: DiffNode, view: View) -> tuple[StyledSpan, ...]:
    """Materialize a review for callers that reuse its styled spans."""

    return tuple(iter_render_diff(node, view))


def iter_render_diff(node: DiffNode, view: View) -> Iterator[StyledSpan]:
    """Emit a review one physical line at a time, ending with exactly one LF."""

    if node.status is DiffStatus.UNCHANGED:
        return
    for line in _render_node(node, None, 0, view, comma=False):
        yield from line.spans
        yield _LF


def _render_node(
    node: DiffNode,
    label: str | None,
    indent: int,
    view: View,
    *,
    comma: bool,
    identity_key: str | None = None,
) -> Iterator[_Line]:
    old = node.old
    new = node.new
    if node.status is not DiffStatus.MODIFIED:
        raw = old if node.status is DiffStatus.REMOVED else new
        yield from _render_raw(
            raw,
            label,
            indent,
            view,
            node.status,
            comma=comma,
            identity_key=identity_key,
        )
    elif (isinstance(old, dict) and isinstance(new, dict)) or (
        isinstance(old, list) and isinstance(new, list)
    ):
        yield from _render_container(
            node, label, indent, view, comma=comma, identity_key=identity_key
        )
    elif isinstance(old, str) and isinstance(new, str):
        yield from _render_string_change(old, new, label, indent, view, comma=comma)
    elif json_kind(old) == json_kind(new):
        text = f"{_label(label)}{_scalar_text(old)} -> {_scalar_text(new)}"
        yield _uniform_line("~ ", indent, text, StyleRole.MODIFIED, comma=comma)
    else:
        yield _uniform_line(
            "~ ",
            indent,
            f"{_label(label)}{json_kind(old)} -> {json_kind(new)}",
            StyleRole.MODIFIED,
        )
        yield from _render_raw(
            old, label, indent + 1, view, DiffStatus.REMOVED, comma=False
        )
        yield from _render_raw(
            new, label, indent + 1, view, DiffStatus.ADDED, comma=comma
        )


def _render_container(
    node: DiffNode,
    label: str | None,
    indent: int,
    view: View,
    *,
    comma: bool,
    identity_key: str | None,
) -> Iterator[_Line]:
    children: Sequence[ObjectMember | ArrayEntry]
    if isinstance(node.new, dict):
        opening, closing, noun = "{", "}", "field"
        children = node.object_members
    else:
        opening, closing, noun = "[", "]", "item"
        children = node.array_entries
    yield _uniform_line("~ ", indent, _label(label) + opening, StyleRole.MODIFIED)
    move_prefixes = None
    for item in _project_siblings(children, view, identity_key):
        if isinstance(item, _Omission):
            yield _omission_line(item.count, indent + 1, noun)
            continue
        child = children[item]
        keep_key = None
        if isinstance(child, ObjectMember):
            child_label = _key_text(child.key)
        else:
            child_label = (
                f"[old {child.old_index}]"
                if child.new_index is None
                else f"[{child.new_index}]"
            )
            if child.moved:
                if move_prefixes is None:
                    move_prefixes = _move_prefixes(node)
                yield _move_note(child, indent + 1, *move_prefixes)
            elif child.evidence is not None:
                keep_key = child.evidence.key
        # Each skipped run still has an omission line. A visible child needs
        # a comma exactly when another original sibling follows it.
        yield from _render_node(
            child.node,
            child_label,
            indent + 1,
            view,
            comma=item + 1 < len(children),
            identity_key=keep_key,
        )
    yield _uniform_line("  ", indent, closing, comma=comma)


def _move_prefixes(node: DiffNode) -> tuple[str, str]:
    """Format parent paths once, even when every entry changes position."""

    old, new = node.old_path, node.new_path
    assert old is not None and new is not None
    if old != new:
        return _path_text(old), _path_text(new)
    # The enclosing key already carries the omission count. Keep the two
    # indexes readable instead of repeating that key twice per move.
    if any(
        isinstance(key, str) and len(key) >= BLOB_HARD_CODE_POINT_LIMIT for key in old
    ):
        return "…", "…"
    parent = _path_text(old)
    return parent, parent


def _move_note(
    entry: ArrayEntry, indent: int, old_parent: str, new_parent: str
) -> _Line:
    evidence = entry.evidence
    old_path = f"{old_parent}[{entry.old_index}]"
    new_path = f"{new_parent}[{entry.new_index}]"
    if evidence is not None and evidence.kind is MatchKind.IDENTITY:
        reason = (
            f"matched by {_key_text(evidence.key or '')}: "
            f"{_identity_text(evidence.key_value)}"
        )
    else:
        reason = "unique exact match"
    if (
        entry.old_index == entry.new_index
        and entry.node.old_path == entry.node.new_path
    ):
        movement = f"relative order changed at {new_path}"
    else:
        movement = f"moved from {old_path} to {new_path}"
    return _uniform_line("> ", indent, f"{movement} ({reason})", StyleRole.PROVENANCE)


def _project_siblings(
    children: Sequence[ObjectMember | ArrayEntry],
    view: View,
    identity_key: str | None,
) -> Iterator[int | _Omission]:
    """Keep context and the matching field without a full projection list."""

    if view is View.FULL:
        yield from range(len(children))
        return

    start = 0
    pinned = None
    for index, child in enumerate(children):
        if child.node.status is DiffStatus.UNCHANGED and not (
            isinstance(child, ArrayEntry) and child.moved
        ):
            if isinstance(child, ObjectMember) and child.key == identity_key:
                pinned = index
            continue
        if start < index:
            yield from _unchanged_run(start, index, len(children), view, pinned)
        yield index
        start = index + 1
        pinned = None
    if start < len(children):
        yield from _unchanged_run(start, len(children), len(children), view, pinned)


def _unchanged_run(
    start: int, end: int, size: int, view: View, pinned: int | None
) -> Iterator[int | _Omission]:
    visible: set[int] = set()
    if view is View.REVIEW:
        if start > 0:
            visible.add(start)
        if end < size:
            visible.add(end - 1)
    if pinned is not None:
        visible.add(pinned)
    for position in sorted(visible):
        if start < position:
            yield _Omission(position - start)
        yield position
        start = position + 1
    if start < end:
        yield _Omission(end - start)


def _omission_line(count: int, indent: int, noun: str) -> _Line:
    return _uniform_line(
        "… ", indent, f"{count} unchanged {_plural(noun, count)} omitted"
    )


def _raw_children(
    value: dict[str, JsonValue] | list[JsonValue],
) -> Iterator[tuple[str | int, JsonValue]]:
    return iter(value.items()) if isinstance(value, dict) else enumerate(value)


def _raw_label(key: str | int, status: DiffStatus) -> str:
    if isinstance(key, str):
        return _key_text(key)
    return f"[old {key}]" if status is DiffStatus.REMOVED else f"[{key}]"


def _render_raw(
    value: JsonValue,
    label: str | None,
    indent: int,
    view: View,
    status: DiffStatus,
    *,
    comma: bool,
    identity_key: str | None = None,
) -> Iterator[_Line]:
    """Stream a one-sided subtree or unchanged context without diff nodes."""

    prefix, role = _RAW_STYLE[status]
    if isinstance(value, str) and _requires_bounded_scalar_string(value):
        excerpt = bounded_excerpt(
            value, excerpt_cells_for_view(view), _escape_json_fragment
        )
        yield _uniform_line(
            prefix,
            indent,
            f"{_label(label)}<long string: {len(value)} code points>",
            role,
        )
        yield _excerpt_line(
            prefix, indent + 1, excerpt.text, excerpt.omitted, role, comma=comma
        )
        return
    if not isinstance(value, (dict, list)):
        yield _uniform_line(
            prefix, indent, _label(label) + _scalar_text(value), role, comma=comma
        )
        return

    opening, closing = ("{", "}") if isinstance(value, dict) else ("[", "]")
    if not value:
        yield _uniform_line(
            prefix, indent, _label(label) + opening + closing, role, comma=comma
        )
        return

    if (
        status is not DiffStatus.UNCHANGED
        and view is View.SUMMARY
        and _descendant_count(value, SUBTREE_SUMMARY_THRESHOLD)
        > SUBTREE_SUMMARY_THRESHOLD
    ):
        preview, _ = _render_summary_preview(value, label, indent, status)
        if comma:
            preview[-1].add_comma()
        yield from preview
        return

    visible = len(value)
    children = _raw_children(value)
    if status is DiffStatus.UNCHANGED:
        if view is View.SUMMARY:
            visible = 0
        elif view is View.REVIEW:
            visible = 1
            # A single identifying field is more useful than an arbitrary
            # first field. The other members stay folded into one count.
            if identity_key is not None and isinstance(value, dict):
                children = iter(((identity_key, value[identity_key]),))

    yield _uniform_line(prefix, indent, _label(label) + opening, role)
    for index, (key, child) in enumerate(islice(children, visible)):
        yield from _render_raw(
            child,
            _raw_label(key, status),
            indent + 1,
            view,
            status,
            comma=index + 1 < len(value),
        )
    if visible < len(value):
        noun = "field" if isinstance(value, dict) else "item"
        yield _omission_line(len(value) - visible, indent + 1, noun)
    yield _uniform_line(prefix, indent, closing, role, comma=comma)


def _render_summary_preview(
    value: dict[str, JsonValue] | list[JsonValue],
    label: str | None,
    indent: int,
    status: DiffStatus,
) -> tuple[list[_Line], int]:
    """Return a bounded preview and its exact number of nested values.

    A parent may need to collapse after previewing a child. Reuse that
    child's count instead of walking the entire subtree again at each level.
    """

    prefix, role = _RAW_STYLE[status]
    opening, closing = ("{", "}") if isinstance(value, dict) else ("[", "]")
    lines = [_uniform_line(prefix, indent, _label(label) + opening, role)]
    items = _raw_children(value)
    shown = 0
    oversized_key = False
    for index, (key, child) in enumerate(islice(items, SUMMARY_PREVIEW_CHILDREN)):
        if isinstance(key, str) and len(key) >= BLOB_HARD_CODE_POINT_LIMIT:
            oversized_key = True
        child_label = _raw_label(key, status)
        count = _descendant_count(child, SUBTREE_SUMMARY_THRESHOLD)
        if isinstance(child, (dict, list)) and count > SUBTREE_SUMMARY_THRESHOLD:
            child_lines, count = _render_summary_preview(
                child, child_label, indent + 1, status
            )
            if index + 1 < len(value):
                child_lines[-1].add_comma()
            lines.extend(child_lines)
        else:
            lines.extend(
                _render_raw(
                    child,
                    child_label,
                    indent + 1,
                    View.SUMMARY,
                    status,
                    comma=index + 1 < len(value),
                )
            )
        shown += 1 + count

    omitted = sum(1 + _descendant_count(child) for _, child in items)
    if omitted:
        lines.append(
            _uniform_line(
                prefix,
                indent + 1,
                f"… {omitted} {status.value} "
                f"{_plural('nested value', omitted)} omitted",
                role,
            )
        )
    lines.append(_uniform_line(prefix, indent, closing, role))
    total = shown + omitted
    if (
        not oversized_key
        and len(lines) <= SUMMARY_PREVIEW_ROW_LIMIT
        and sum(
            display_width("".join(span.text for span in line.spans)) for line in lines
        )
        <= SUMMARY_PREVIEW_CELL_LIMIT
    ):
        return lines, total
    text = (
        f"{_label(label)}{opening} … {total} {status.value} "
        f"{_plural('nested value', total)} omitted {closing}"
    )
    return [_uniform_line(prefix, indent, text, role)], total


def _render_string_change(
    old: str,
    new: str,
    label: str | None,
    indent: int,
    view: View,
    *,
    comma: bool,
) -> Iterator[_Line]:
    change = project_string_diff(
        build_string_diff(old, new), view, _escape_json_fragment
    )
    if isinstance(change, ShortStringDiff):
        head = "~ " + "  " * indent + _label(label) + '"'
        spans = [StyledSpan(head, StyleRole.MODIFIED)]
        spans.extend(
            _fragment_span(fragment, old, new) for fragment in change.fragments
        )
        spans.append(StyledSpan('"', StyleRole.MODIFIED))
        line = _Line(spans)
        if comma:
            line.add_comma()
        yield line
    elif isinstance(change, MultilineStringDiff):
        yield from _render_multiline_string(change, label, indent, comma=comma)
    else:
        yield from _render_long_string(change, label, indent, comma=comma)


def _is_sign(source: str, offset: int | None, *, before: bool = False) -> bool:
    if offset is None:
        return False
    index = offset - 1 if before else offset
    return 0 <= index < len(source) and source[index] in "-+"


def _fragment_span(fragment: TextFragment, old: str, new: str) -> StyledSpan:
    escaped = _escape_json_fragment(fragment.text)
    # At a fragment boundary a bracket may touch a sign on either side
    # of the original change, or one of our own surrounding markers.
    marked = fragment.kind is not FragmentKind.UNCHANGED
    if escaped.startswith("]") and (
        marked
        or _is_sign(old, fragment.old_start, before=True)
        or _is_sign(new, fragment.new_start, before=True)
    ):
        escaped = "\\u005d" + escaped[1:]
    if escaped.endswith("[") and (
        marked or _is_sign(old, fragment.old_end) or _is_sign(new, fragment.new_end)
    ):
        escaped = escaped[:-1] + "\\u005b"
    if fragment.kind is FragmentKind.REMOVED:
        return StyledSpan(f"[-{escaped}-]", StyleRole.REMOVED)
    if fragment.kind is FragmentKind.ADDED:
        return StyledSpan(f"[+{escaped}+]", StyleRole.ADDED)
    return StyledSpan(escaped)


def _render_multiline_string(
    string_diff: MultilineStringDiff,
    label: str | None,
    indent: int,
    *,
    comma: bool,
) -> Iterator[_Line]:
    rows = string_diff.rows
    # Trailing omission notes belong after the comma on the last content row.
    last = len(rows) - 1
    while last >= 0 and rows[last].kind not in _LINE_STYLE:
        last -= 1
    preview = "; preview" if string_diff.is_preview else ""
    yield _uniform_line(
        "~ ",
        indent,
        (
            f"{_label(label)}<multiline string: "
            f"{string_diff.old_line_count} -> {string_diff.new_line_count} "
            f"logical lines{preview}>"
        ),
        StyleRole.MODIFIED,
        comma=comma and last < 0,
    )
    for index, row in enumerate(rows):
        if row.kind not in _LINE_STYLE:
            if row.kind is LineKind.OMITTED:
                action = "unchanged"
            elif row.kind is LineKind.REMOVED_OMITTED:
                action = "old" if string_diff.is_preview else "removed"
            else:
                action = "new" if string_diff.is_preview else "added"
            count = row.omitted_code_points
            detail = f" / {count} {_plural('code point', count)}" if count else ""
            yield _uniform_line(
                "… ",
                indent + 1,
                f"{row.count} {action} {_plural('line', row.count)}{detail} omitted",
            )
            continue
        prefix, role = _LINE_STYLE[row.kind]
        if row.fragments:
            line = _multiline_fragment_line(row, prefix, role, indent + 1)
        else:
            line = _uniform_line(
                prefix,
                indent + 1,
                _multiline_row_text(row.text, row.omitted_code_points),
                role,
            )
        if comma and index == last:
            line.add_comma()
        yield line


def _multiline_fragment_line(
    row: LineRow,
    prefix: str,
    role: StyleRole,
    indent: int,
) -> _Line:
    spans = [StyledSpan(prefix + "  " * indent + '"', role)]
    old, new = (row.text, "") if row.kind is LineKind.REMOVED else ("", row.text)
    spans.extend(_fragment_span(fragment, old, new) for fragment in row.fragments)
    spans.append(StyledSpan('"', role))
    if row.omitted_code_points:
        count = row.omitted_code_points
        spans.append(
            StyledSpan(
                (
                    f" ({count} {_plural('code point', count)} "
                    "omitted within logical line)"
                ),
                role,
            )
        )
    return _Line(spans)


def _multiline_row_text(text: str, omitted: int) -> str:
    rendered = _json_string(text)
    if not omitted:
        return rendered
    return (
        f"{rendered} ({omitted} "
        f"{_plural('code point', omitted)} omitted within logical line)"
    )


def _render_long_string(
    string_diff: ProjectedLongStringDiff,
    label: str | None,
    indent: int,
    *,
    comma: bool,
) -> Iterator[_Line]:
    hunk_count = len(string_diff.hunks)
    yield _uniform_line(
        "~ ",
        indent,
        (
            f"{_label(label)}<long string: {string_diff.old_length} -> "
            f"{string_diff.new_length} code points; {hunk_count} "
            f"{_plural('hunk', hunk_count)}>"
        ),
        StyleRole.MODIFIED,
        comma=comma and not hunk_count,
    )
    if not hunk_count:
        return

    old_end = new_end = 0
    for ordinal, hunk in enumerate(string_diff.hunks, start=1):
        old, new = hunk.old_excerpt, hunk.new_excerpt
        gap = _long_omission_text(
            old.source_start - old_end,
            new.source_start - new_end,
            "before" if ordinal == 1 else "between hunks",
        )
        if gap is not None:
            yield _uniform_line("… ", indent + 1, gap)
        yield _uniform_line(
            "~ ",
            indent + 1,
            (
                f"hunk {ordinal}/{hunk_count} "
                f"(old {hunk.old_start}:{hunk.old_end}; "
                f"new {hunk.new_start}:{hunk.new_end})"
            ),
            StyleRole.MODIFIED,
        )
        yield _excerpt_line("- ", indent + 2, old.text, old.omitted, StyleRole.REMOVED)
        yield _excerpt_line(
            "+ ",
            indent + 2,
            new.text,
            new.omitted,
            StyleRole.ADDED,
            comma=comma and ordinal == hunk_count,
        )
        old_end, new_end = old.source_end, new.source_end

    trailing = _long_omission_text(
        string_diff.old_length - old_end, string_diff.new_length - new_end, "after"
    )
    if trailing is not None:
        yield _uniform_line("… ", indent + 1, trailing)


def _long_omission_text(
    old_count: int,
    new_count: int,
    location: str,
) -> str | None:
    if old_count == new_count == 0:
        return None
    if old_count == new_count:
        return (
            f"{old_count} unchanged {_plural('code point', old_count)} "
            f"omitted {location}"
        )
    return f"{old_count} old / {new_count} new unchanged code points omitted {location}"


def _excerpt_line(
    prefix: str,
    indent: int,
    text: str,
    omitted: int,
    role: StyleRole,
    *,
    comma: bool = False,
) -> _Line:
    suffix = ""
    if omitted:
        suffix = f" ({omitted} {_plural('code point', omitted)} omitted within excerpt)"
    return _uniform_line(
        prefix,
        indent,
        _json_string(text) + suffix,
        role,
        comma=comma,
    )


def _uniform_line(
    prefix: str,
    indent: int,
    text: str,
    role: StyleRole = StyleRole.DEFAULT,
    *,
    comma: bool = False,
) -> _Line:
    line = _Line([StyledSpan(prefix + "  " * indent + text, role)])
    if comma:
        line.add_comma()
    return line


def _label(label: str | None) -> str:
    return "" if label is None else f"{label}: "


def _scalar_text(value: JsonValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, JsonNumber):
        return value.lexeme
    assert isinstance(value, str)
    return _json_string(value)


def _identity_text(value: JsonValue) -> str:
    if isinstance(value, str) and _requires_bounded_scalar_string(value):
        excerpt = bounded_excerpt(value, escape_for_width=_escape_json_fragment)
        return (
            f"<long string: {len(value)} code points; excerpt "
            f"{_json_string(excerpt.text)}; "
            f"{excerpt.omitted} {_plural('code point', excerpt.omitted)} "
            "omitted within excerpt>"
        )
    return _scalar_text(value)


def _key_text(key: str) -> str:
    if len(key) < BLOB_HARD_CODE_POINT_LIMIT:
        return _json_string(key)
    excerpt = bounded_excerpt(key, escape_for_width=_escape_json_fragment)
    if not excerpt.omitted:
        return _json_string(key)
    return (
        f"<key {_json_string(excerpt.text)}, {excerpt.omitted} "
        f"{_plural('code point', excerpt.omitted)} omitted>"
    )


def _json_string(value: str) -> str:
    return f'"{_escape_json_fragment(value)}"'


_SHORT_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _escape_json_fragment(value: str) -> str:
    """Quote controls and literal marker pairs for both sizing and display."""

    if (
        value.isascii()
        and value.isprintable()
        and '"' not in value
        and "\\" not in value
        and "[" not in value
        and "]" not in value
    ):
        return value

    parts: list[str] = []
    for index, character in enumerate(value):
        if character == "[" and index + 1 < len(value) and value[index + 1] in "-+":
            parts.append("\\u005b")
        elif character == "]" and index > 0 and value[index - 1] in "-+":
            parts.append("\\u005d")
        elif character in _SHORT_ESCAPES:
            parts.append(_SHORT_ESCAPES[character])
        elif requires_visible_escape(character):
            parts.append(f"\\u{ord(character):04x}")
        else:
            parts.append(character)
    return "".join(parts)


def _path_text(path: JsonPath) -> str:
    parts = ["$"]
    for part in path:
        if isinstance(part, int):
            parts.append(f"[{part}]")
        elif (
            len(part) < BLOB_HARD_CODE_POINT_LIMIT
            and part.isidentifier()
            and not any(map(requires_visible_escape, part))
        ):
            parts.append(f".{part}")
        else:
            parts.append(f"[{_key_text(part)}]")
    return "".join(parts)


def _descendant_count(value: JsonValue, limit: int | None = None) -> int:
    """Return an exact count, or stop once a preview threshold is exceeded."""

    if not isinstance(value, (list, dict)):
        return 0
    count = len(value)
    if limit is not None and count > limit:
        return count
    children = value.values() if isinstance(value, dict) else value
    for child in children:
        if isinstance(child, (list, dict)):
            count += _descendant_count(child, None if limit is None else limit - count)
            if limit is not None and count > limit:
                return count
    return count


def _requires_bounded_scalar_string(value: str) -> bool:
    return (
        len(value) >= BLOB_HARD_CODE_POINT_LIMIT
        or classify_string_mode(value, "") is StringMode.BLOB
    )


def _plural(noun: str, count: int) -> str:
    return noun if count == 1 else f"{noun}s"
