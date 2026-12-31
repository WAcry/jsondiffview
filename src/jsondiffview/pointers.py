"""JSON Pointer selection and copy-on-write object field exclusions."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TypeAlias

from .model import InputError, JsonPath, JsonPathPart, JsonValue, bounded_text_repr

_Step: TypeAlias = tuple[JsonPathPart, JsonValue]


def to_pointer(path: JsonPath) -> str:
    """Encode an absolute path as a JSON Pointer string (RFC 6901)."""

    return "".join(
        "/" + str(part).replace("~", "~0").replace("/", "~1") for part in path
    )


def validate_pointer(pointer: str, *, field: bool = False) -> None:
    """Check syntax before the CLI reads files or blocks on stdin."""

    if not pointer:
        if field:
            raise InputError(
                "cannot ignore the document root. Specify an object field."
            )
        return
    if not pointer.startswith("/"):
        raise InputError(
            f"invalid JSON Pointer {bounded_text_repr(pointer)}: "
            "use an empty string for the root or start with '/'."
        )
    if re.search(r"~(?![01])", pointer):
        raise InputError(
            f"invalid JSON Pointer {bounded_text_repr(pointer)}: "
            "escape '~' as '~0' and '/' as '~1'."
        )


def _tokens(pointer: str, *, field: bool = False) -> list[str]:
    validate_pointer(pointer, field=field)
    if not pointer:
        return []
    return [
        part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")
    ]


def _index(token: str, size: int) -> int | None:
    # A longer index cannot fit, and int() can reject very long digit strings.
    if len(token) > len(str(size)) or not re.fullmatch(r"0|[1-9][0-9]*", token):
        return None
    index = int(token)
    return index if index < size else None


def select(value: JsonValue, pointer: str) -> tuple[JsonPath, JsonValue] | None:
    """Locate a value and its typed path. Only a missing target returns None."""

    path: list[JsonPathPart] = []
    for token in _tokens(pointer):
        if isinstance(value, dict) and token in value:
            path.append(token)
            value = value[token]
        elif isinstance(value, list):
            index = _index(token, len(value))
            if index is None:
                return None
            path.append(index)
            value = value[index]
        else:
            return None
    return tuple(path), value


def omit_fields(value: JsonValue, pointers: tuple[str, ...]) -> JsonValue:
    """Ignore object fields. The '*' token ranges over arrays only."""

    if not pointers:
        return value
    result = value
    # Resolve against the original document. Apply children before their
    # parents so overlapping rules cannot hide an invalid array deletion.
    for pointer in sorted(set(pointers), key=lambda p: (-p.count("/"), p)):
        tokens = _tokens(pointer, field=True)
        for path, key in _fields(value, tokens, pointer):
            result = _copy_branch(value, result)
            target = result
            for part, original in path:
                if isinstance(part, str):
                    assert isinstance(target, dict)
                    child = _copy_branch(original, target[part])
                    target[part] = child
                else:
                    assert isinstance(target, list)
                    child = _copy_branch(original, target[part])
                    target[part] = child
                target = child
            assert isinstance(target, dict)
            target.pop(key, None)
    return result


def _copy_branch(
    original: JsonValue, current: JsonValue
) -> dict[str, JsonValue] | list[JsonValue]:
    """Copy each changed ancestor at most once, even across wildcard rules."""

    assert isinstance(current, (dict, list))
    return current.copy() if current is original else current


def _fields(
    value: JsonValue, tokens: list[str], pointer: str
) -> Iterator[tuple[tuple[_Step, ...], str]]:
    """Walk matches depth first, keeping one iterator per path component."""

    stack = [_children(value, tokens[0])]
    path: list[_Step] = []
    while stack:
        entry = next(stack[-1], None)
        if entry is None:
            stack.pop()
            if path:
                path.pop()
        elif len(stack) == len(tokens):
            key, _ = entry
            if isinstance(key, int):
                raise InputError(
                    f"cannot ignore array elements at {bounded_text_repr(pointer)}. "
                    "Specify an object field to preserve array indexes."
                )
            yield tuple(path), key
        else:
            path.append(entry)
            stack.append(_children(entry[1], tokens[len(stack)]))


def _children(value: JsonValue, token: str) -> Iterator[_Step]:
    if isinstance(value, dict) and token in value:
        yield token, value[token]
    elif isinstance(value, list):
        if token == "*":
            yield from enumerate(value)
        else:
            index = _index(token, len(value))
            if index is not None:
                yield index, value[index]
