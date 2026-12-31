"""Contract tests for the JSON Schema shipped with the package."""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from jsondiffview.diff import build_diff
from jsondiffview.parser import decode_json_bytes
from jsondiffview.report import json_chunks

_SCHEMA = json.loads(files("jsondiffview").joinpath("report.schema.json").read_bytes())
_VALIDATOR = Draft202012Validator(_SCHEMA)
_OLD = '[{"id":1},{"id":2,"active":false}]'
_NEW = '[{"id":2,"active":true},{"id":1}]'


def _report(
    old: str,
    new: str,
    *,
    values: bool = True,
    offset: int = 0,
    limit: int | None = None,
) -> dict[str, Any]:
    tree = build_diff(
        decode_json_bytes(old.encode(), "old"), decode_json_bytes(new.encode(), "new")
    )
    text = "".join(json_chunks(tree, values=values, offset=offset, limit=limit))
    report: dict[str, Any] = json.loads(text)
    _VALIDATOR.validate(report)
    return report


def test_shipped_schema_uses_the_declared_draft() -> None:
    assert _SCHEMA["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(_SCHEMA)


@pytest.mark.parametrize("values", [True, False])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('{"stable":1.00}', '{"stable":1e0}'),
        ("null", "1.0"),
        ("1e0", "1"),
        ('"text"', "null"),
        ("true", '"text"'),
        ("[1]", '{"a":2}'),
        ('{"a":2}', "[1]"),
        (r'{"gone":null,"":1}', r'{"a/b~c\n":null,"":2}'),
        ("[1,null]", "[null,1]"),
        (_OLD, _NEW),
    ],
)
def test_report_shapes_match_the_schema(old: str, new: str, values: bool) -> None:
    _report(old, new, values=values)


def test_streamed_members_keep_exact_keys_values_and_separators() -> None:
    # Force several batches, then alternate long keys and nested values.
    key = '雪"\\\n' * 5_000
    payload = {
        **dict.fromkeys((f"key{i}" for i in range(4_000)), True),
        key: None,
        "nested": [{"quoted": key}, -1, False, None, "🙂"],
        "tail": 2,
    }
    expected = json.dumps(payload, separators=(",", ":"))
    tree = build_diff(None, decode_json_bytes(expected.encode(), "new"))
    output = "".join(json_chunks(tree, values=True, offset=0, limit=None))
    assert f'"new":{expected}' in output
    _VALIDATOR.validate(json.loads(output))


def test_empty_page_is_distinct_from_equality() -> None:
    page = _report(_OLD, _NEW, offset=5, limit=1)
    assert page["changes"] == []
    page["equal"] = True
    assert not _VALIDATOR.is_valid(page)

    equal = _report("0", "0", limit=0)
    equal["equal"] = False
    assert not _VALIDATOR.is_valid(equal)


@pytest.mark.parametrize("values", [True, False])
@pytest.mark.parametrize(
    ("old", "new"),
    [('{"a":null}', "{}"), ("{}", '{"a":null}'), ("1", "2"), (_OLD, _NEW)],
)
def test_values_flag_controls_required_and_forbidden_payloads(
    old: str, new: str, values: bool
) -> None:
    report = _report(old, new, values=values, limit=1)
    report["values"] = not values
    assert not _VALIDATOR.is_valid(report)


@pytest.mark.parametrize(
    "patch",
    [
        {"old_path": ""},
        {"old_type": "null"},
        {"old": None},
        {"new_path": None},
        {"new_path": "a"},
        {"new_path": "/bad~"},
        {"new_path": "/bad~2"},
        {"new_type": None},
        {"new_type": "string"},
        {"match": {"kind": "exact"}},
        {"kind": "modified"},
        {"kind": "unknown"},
    ],
)
def test_added_null_has_only_a_new_side(patch: dict[str, object]) -> None:
    report = _report("{}", '{"a":null}')
    report["changes"][0].update(patch)
    assert not _VALIDATOR.is_valid(report)


@pytest.mark.parametrize(
    "patch",
    [
        {"old": {}},
        {"new": {}},
        {"old_type": "array"},
        {"match": {"kind": "exact", "key": "id"}},
        {"match": {"kind": "identity", "value": 2}},
        {"match": {"kind": "identity", "key": "id", "value": None}},
        {"match": {"kind": "identity", "key": "id", "value": []}},
    ],
)
def test_moved_item_requires_specific_evidence(patch: dict[str, object]) -> None:
    report = _report(_OLD, _NEW)
    move = next(item for item in report["changes"] if item["kind"] == "moved")
    move.update(patch)
    assert not _VALIDATOR.is_valid(report)


def test_numeric_categories_and_counts_are_checked() -> None:
    report = _report("1", "1.00")
    report["changes"][0]["old"] = 1.5
    assert not _VALIDATOR.is_valid(report)
    report = _report("1", "1.00")
    report["counts"]["modified"] = -1
    assert not _VALIDATOR.is_valid(report)
