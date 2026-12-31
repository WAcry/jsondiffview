"""JSON Pointers retain the original document's keys and array indexes."""

from __future__ import annotations

from itertools import permutations

import pytest

from jsondiffview.model import InputError, JsonPath, JsonValue
from jsondiffview.parser import decode_json_bytes
from jsondiffview.pointers import omit_fields, select, to_pointer


@pytest.mark.parametrize(
    ("path", "pointer"),
    [
        ((), ""),
        (("",), "/"),
        (("", ""), "//"),
        (("a/b", "~key", 0, ""), "/a~1b/~0key/0/"),
        (("~1", "~~", "~/"), "/~01/~0~0/~0~1"),
        (("text.%2F", "a b", "中文\x00\n"), "/text.%2F/a b/中文\x00\n"),
        (("01", "*", "-"), "/01/*/-"),
    ],
)
def test_rfc_6901_round_trip(path: JsonPath, pointer: str) -> None:
    assert to_pointer(path) == pointer
    value: JsonValue = True
    for part in reversed(path):
        value = [value] if isinstance(part, int) else {part: value}
    assert select(value, pointer) == (path, True)


def test_null_and_missing_are_distinct() -> None:
    assert select(None, "") == ((), None)
    assert select({"x": [None]}, "/x/0") == (("x", 0), None)
    assert select({"x": [None]}, "/x/1") is None
    assert select({"x": [None]}, "/x/0/y") is None
    assert select({"x": True}, "/y") is None


def test_matching_does_not_normalize_unicode_or_decode_uri_fragments() -> None:
    data: JsonValue = {"café": True, "%2F": False}
    assert select(data, "/cafe\u0301") is None
    assert select(data, "/%2F") == (("%2F",), False)


@pytest.mark.parametrize(
    "token",
    ["", "01", "-1", "-", "+1", "1 ", " 0", "0\n", "1.0", "\uff11", "\u0663", "*"],
)
def test_only_canonical_ascii_indexes_select_array_items(token: str) -> None:
    pointer = f"/{token}"
    assert select([True, False], pointer) is None
    assert select({token: True}, pointer) == ((token,), True)


def test_indexes_can_have_multiple_digits_and_unbounded_tokens_cannot_crash() -> None:
    assert select([True] * 11, "/10") == ((10,), True)
    huge = "9" * 50_000
    value: JsonValue = [{"ts": True}]
    assert select(value, "/" + huge) is None
    assert omit_fields(value, (f"/{huge}/ts",)) is value
    assert select({huge: None}, "/" + huge) == ((huge,), None)


@pytest.mark.parametrize("pointer", ["a", "#", "#/a", "/~", "/~~0", "/missing/~9"])
def test_bad_syntax_is_reported_even_when_prefix_is_missing(pointer: str) -> None:
    with pytest.raises(InputError, match="invalid JSON Pointer"):
        select(None, pointer)
    with pytest.raises(InputError, match="invalid JSON Pointer"):
        omit_fields(None, (pointer,))


def test_error_excerpts_are_bounded_and_on_one_line() -> None:
    with pytest.raises(InputError) as error:
        select(None, "/\u202e\n" + "x" * 10_000 + "~")
    message = str(error.value)
    assert len(message) < 300
    assert "code points omitted" in message
    assert "\u202e" not in message
    assert "\n" not in message


def test_omit_fields_copies_only_ancestors_of_present_fields() -> None:
    untouched: JsonValue = {"id": "stable"}
    changed: JsonValue = {"id": "changed", "ts": None}
    items: list[JsonValue] = [changed, untouched, None]
    original: dict[str, JsonValue] = {"items": items, "context": untouched}
    assert omit_fields(original, ()) is original
    assert omit_fields(original, ("/items/*/missing", "/extra")) is original
    result = omit_fields(original, ("/items/*/ts",))
    assert isinstance(result, dict)
    assert result is not original
    assert result["context"] is untouched
    filtered = result["items"]
    assert isinstance(filtered, list)
    assert filtered is not items
    assert filtered == [{"id": "changed"}, untouched, None]
    assert filtered[0] is not changed
    assert filtered[1] is untouched
    assert original["items"] is items
    assert items[0] == {"id": "changed", "ts": None}


def test_exact_index_only_filters_that_item_even_when_references_are_shared() -> None:
    entry: JsonValue = {"ts": True}
    assert omit_fields([entry, entry], ("/1/ts",)) == [entry, {}]
    assert entry == {"ts": True}


def test_wildcards_walk_arrays_and_keep_literal_object_asterisks() -> None:
    original: JsonValue = {
        "groups": [[{"a/b": None, "~": False}], [], [None, {"a/b": True}]],
        "*": {"": True},
        "untouched": {"": True},
    }
    assert omit_fields(original, ("/groups/*/*/a~1b", "/*/")) == {
        "groups": [[{"~": False}], [], [None, {}]],
        "*": {},
        "untouched": {"": True},
    }


def test_overlapping_rules_do_not_depend_on_order() -> None:
    original: JsonValue = [
        {"m": {"ts": True, "id": "a"}, "flag": False},
        {"m": {"ts": True, "id": "b"}, "flag": True},
    ]
    for rules in permutations(("/*/m/ts", "/0/m/ts", "/0/m", "/1/flag")):
        assert omit_fields(original, (*rules, "/0/m")) == [
            {"flag": False},
            {"m": {"id": "b"}},
        ]


def test_array_element_errors_are_not_hidden_by_ancestor_rules() -> None:
    original: JsonValue = {"items": [None]}
    for pointer in ("/items/0", "/items/*"):
        for rules in permutations(("/items", pointer)):
            with pytest.raises(InputError, match="cannot ignore array elements"):
                omit_fields(original, rules)
    assert omit_fields(original, ("/items/1", "/items/-", "/items/01")) is original
    assert omit_fields(original, ("/items",)) == {}
    assert original == {"items": [None]}


def test_wildcard_rejects_array_deletion_after_matching_an_object_field() -> None:
    value: JsonValue = [{"0": True}, [False]]
    with pytest.raises(InputError, match="cannot ignore array elements"):
        omit_fields(value, ("/*/0",))
    assert value == [{"0": True}, [False]]
    assert omit_fields([{"0": True}, []], ("/*/0",)) == [{}, []]


def test_cannot_ignore_document_root() -> None:
    with pytest.raises(InputError, match="document root"):
        omit_fields(None, ("",))


def test_deep_rules_do_not_use_the_python_call_stack() -> None:
    value: JsonValue = {"ts": None}
    for _ in range(1_500):
        value = [value]
    pointer = "/0" * 1_500
    filtered = omit_fields(value, ("/*" * 1_500 + "/ts",))
    assert select(filtered, pointer + "/ts") is None
    assert select(value, pointer + "/ts") is not None


def test_omission_preserves_number_objects_and_their_source_lexemes() -> None:
    value = decode_json_bytes(b'{"x":1.00,"ts":false}', "doc")
    assert isinstance(value, dict)
    filtered = omit_fields(value, ("/ts",))
    assert isinstance(filtered, dict)
    assert filtered["x"] is value["x"]
