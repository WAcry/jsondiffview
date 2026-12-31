"""Plain and fixed-role ANSI serialization."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from .model import StyledSpan, StyleRole

_ANSI_BY_ROLE = {
    StyleRole.MODIFIED: "\x1b[33m",
    StyleRole.REMOVED: "\x1b[31m",
    StyleRole.ADDED: "\x1b[32m",
    StyleRole.PROVENANCE: "\x1b[36m",
}
_RESET = "\x1b[0m"


def iter_serialize(spans: Iterable[StyledSpan], *, color: bool) -> Iterator[str]:
    """Emit one complete, locally styled piece at a time."""

    for span in spans:
        code = _ANSI_BY_ROLE.get(span.role) if color else None
        if code is None or not span.text:
            yield span.text
        else:
            yield f"{code}{span.text}{_RESET}"


def serialize_plain(spans: Iterable[StyledSpan]) -> str:
    """Concatenate authoritative plain review text."""

    return "".join(iter_serialize(spans, color=False))


def serialize_ansi(spans: Iterable[StyledSpan]) -> str:
    """Wrap each semantic span with a fixed local ANSI style and reset."""

    return "".join(iter_serialize(spans, color=True))
