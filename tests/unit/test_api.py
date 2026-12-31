"""Public API and report invariants."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from typing import Any

import pytest

from jsondiffview import Comparison, InputError, compare
from jsondiffview.parser import CONTAINER_DEPTH_LIMIT, INTEGER_DIGIT_LIMIT

_BEFORE = '{"rows":[{"id":"A"},{"id":"B","v":1}],"gone":null}'
_AFTER = '{"rows":[{"id":"B","v":1.0},{"id":"A"}],"extra":{"a":[null]}}'


def test_move_and_nested_edit_are_separate_ordered_events() -> None:
    result = compare(_BEFORE, _AFTER)
    assert isinstance(result, Comparison)
    assert not result.equal
    assert result.counts == {
        "added": 1,
        "removed": 1,
        "modified": 1,
        "moved": 1,
        "total": 4,
    }
    moved, changed, added, removed = result.changes()
    assert moved == {
        "kind": "moved",
        "old_path": "/rows/1",
        "new_path": "/rows/0",
        "old_type": "object",
        "new_type": "object",
        "match": {"kind": "identity", "key": "id", "value": "B"},
    }
    assert changed == {
        "kind": "modified",
        "old_path": "/rows/1/v",
        "new_path": "/rows/0/v",
        "old_type": "integer",
        "new_type": "decimal",
        "old": 1,
        "new": Decimal("1.0"),
    }
    assert type(changed["old"]) is int
    assert isinstance(changed["new"], Decimal)
    assert added["new_path"] == "/extra" and added["new"] == {"a": [None]}
    assert added["old_path"] is None and "old" not in added
    assert removed["old_type"] == "null" and removed["old"] is None
    assert removed["new_type"] is None and "new" not in removed
    assert "moved from $.rows[1] to $.rows[0]" in result.render()
    assert "\x1b[" in result.render(color=True, view="summary")


def test_equal_results_are_parseable_and_independent_of_spelling() -> None:
    first = b'\xef\xbb\xbf{"a":[0,1.0,true],"b":"value"}'
    second = '\ufeff{"b":"value","a":[-0,1e0,true]}'
    result = compare(first, second)
    assert result.equal and not list(result.changes())
    assert result.render() == ""
    assert json.loads(result.to_json()) == {
        "schema": "jsondiffview/v1",
        "equal": True,
        "values": True,
        "counts": {"added": 0, "removed": 0, "modified": 0, "moved": 0, "total": 0},
        "offset": 0,
        "omitted": 0,
        "changes": [],
    }


@pytest.mark.parametrize("offset", [0, 1, 3, 4, 6, sys.maxsize])
@pytest.mark.parametrize("limit", [0, 1, None, sys.maxsize])
def test_paging_never_changes_equality_counts_or_order(
    offset: int, limit: int | None
) -> None:
    result = compare(_BEFORE, _AFTER)
    stop = None if limit is None else offset + limit
    expected = list(result.changes(values=False))[offset:stop]
    report = json.loads(result.to_json(values=False, offset=offset, limit=limit))
    assert report["changes"] == expected
    assert report["offset"] == offset
    assert report["omitted"] == result.counts["total"] - len(expected)
    assert report["counts"] == result.counts
    assert not report["values"] and not report["equal"]
    assert list(result.changes(values=False, offset=offset, limit=limit)) == expected


def test_no_values_drops_identity_and_content_even_on_large_changes() -> None:
    result = compare(_BEFORE, _AFTER)
    output = result.to_json(values=False)
    assert '"B"' not in output
    assert '"old":' not in output and '"new":' not in output
    moved = next(result.changes(values=False))
    assert moved["match"] == {"kind": "identity", "key": "id"}
    assert "private text" not in compare("null", '"private text"').to_json(values=False)


def test_numeric_values_retain_lexemes_even_inside_added_subtrees() -> None:
    digits = "9" * INTEGER_DIGIT_LIMIT
    payload = f'{{"a":[1.2300e-0400, -0, 0.0, {digits}]}}'
    result = compare("null", payload)
    text = result.to_json()
    assert f'"new":{{"a":[1.2300e-0400,-0,0.0,{digits}]}}' in text
    decoded = json.loads(text, parse_float=Decimal)
    assert decoded["changes"] == list(result.changes())
    assert decoded["changes"][0]["new"]["a"][0] == Decimal("1.23e-400")
    assert decoded["changes"][0]["old_path"] == ""


def test_long_json_and_unusual_key_names_are_lossless() -> None:
    long_string = ('👩🏽‍💻雪\n\t\0"\\\u202e' * 10_000) + "\ud800"
    value = {long_string: [long_string]}
    result = compare("{}", json.dumps(value))
    payload = result.to_json()
    assert payload.count("\n") == 1 and "\x1b" not in payload
    assert json.loads(payload)["changes"] == list(result.changes())
    event = next(result.changes())
    assert event["new"] == value[long_string]
    assert event["new_path"] == "/" + long_string


def test_python_result_mutation_cannot_rewrite_the_comparison() -> None:
    result = compare("{}", '{"data":{"values":[1]}}')
    event = next(result.changes())
    item = event["new"]
    assert isinstance(item, dict)
    item["values"].clear()
    result.counts.clear()
    assert result.counts["total"] == 1
    assert next(result.changes())["new"] == {"values": [1]}


def test_selection_preserves_absolute_paths_and_filters_before_matching() -> None:
    before = '{"list":[{"id":"old","code":"x","time":1,"n":2}],"unrelated":true}'
    after = '{"list":[{"id":"new","code":"x","time":2,"n":3}]}'
    result = compare(
        before,
        after,
        at="/list",
        ignore=["/list/*/time", "/list/*/id"],
        match_keys=["code"],
    )
    (event,) = result.changes()
    assert event["kind"] == "modified"
    assert event["old_path"] == event["new_path"] == "/list/0/n"
    assert "time" not in result.render(view="full")
    assert "unrelated" not in result.render(view="full")
    assert compare(
        before, after, at="/list", ignore=["/list/*/id", "/list/*/time", "/list/*/n"]
    ).equal


def test_selection_distinguishes_missing_from_json_null() -> None:
    result = compare("{}", '{"a/b":{"~":null}}', at="/a~1b/~0")
    assert not result.equal
    assert result.render() == "+ null\n"
    assert next(result.changes())["new_path"] == "/a~1b/~0"
    assert compare('{"a":null}', "{}", at="/a").render() == "- null\n"
    with pytest.raises(InputError, match="either input"):
        compare("{}", "{}", at="/missing")


def test_index_mode_recurses_without_inventing_moves() -> None:
    result = compare('[[{"v":1}],[2,3]]', '[[{"v":2},true],[4]]', array_mode="index")
    assert result.counts == {
        "added": 1,
        "removed": 1,
        "modified": 2,
        "moved": 0,
        "total": 4,
    }
    assert [change["new_path"] for change in result.changes()] == [
        "/0/0/v",
        "/0/1",
        "/1/0",
        None,
    ]
    assert "1 -> 2" in result.render()
    assert compare("[1]", "[2]").counts["total"] == 2
    assert compare("[1]", "[2]", array_mode="index").counts["total"] == 1


def test_all_projections_accept_supported_nesting_and_large_numeric_values() -> None:
    def nested(leaf: str) -> str:
        return "[" * CONTAINER_DEPTH_LIMIT + leaf + "]" * CONTAINER_DEPTH_LIMIT

    result = compare(nested("1"), nested("2"), array_mode="index")
    # Result handles have object identity. The equality of the two source
    # documents is available through .equal and never hashes the tree.
    other = compare(nested("1"), nested("2"), array_mode="index")
    assert not result.equal and len({result, other}) == 2
    assert next(result.changes())["new_path"] == "/0" * CONTAINER_DEPTH_LIMIT
    assert "1 -> 2" in result.render()
    assert json.loads(result.to_json())["changes"] == list(result.changes())
    replaced = compare("null", nested("1"))
    assert json.loads(replaced.to_json())["changes"] == list(replaced.changes())


@pytest.mark.parametrize("old", ['{"a":1,"a":2}', b'"\xff"', "NaN", '"\ud800"'])
def test_invalid_documents_use_a_public_input_error(old: str | bytes) -> None:
    with pytest.raises(InputError, match="old"):
        compare(old, "null")


def test_render_does_not_treat_cli_color_strings_as_truthy() -> None:
    color: Any = "never"
    with pytest.raises(TypeError, match="color"):
        compare("0", "1").render(color=color)


@pytest.mark.parametrize("option", ["match_keys", "ignore"])
@pytest.mark.parametrize("bad", ["id", b"id", [1], {"/id"}, iter(["id"])])
def test_sequences_of_field_names_are_validated(option: str, bad: Any) -> None:
    with pytest.raises(TypeError, match=option):
        compare("[]", "[]", **{option: bad})


@pytest.mark.parametrize(
    "options",
    [
        {"offset": -1},
        {"limit": -1},
        {"limit": sys.maxsize + 1},
        {"offset": True},
        {"limit": False},
        {"values": 1},
    ],
)
def test_invalid_page_options_cannot_produce_an_invalid_report(
    options: dict[str, Any],
) -> None:
    result = compare("1", "2")
    with pytest.raises((ValueError, TypeError)):
        result.to_json(**options)
    with pytest.raises((ValueError, TypeError)):
        list(result.changes(**options))
