"""Array edits should stay local when trusted and repeated values mix."""

from __future__ import annotations

from itertools import product

import pytest

from jsondiffview.diff import build_diff
from jsondiffview.matching import (
    AlignmentStrategy,
    MatchingBudgets,
    match_array,
    match_array_with_stats,
)
from jsondiffview.model import DiffStatus, JsonValue
from jsondiffview.parser import Fingerprint, canonical_fingerprint, decode_json_bytes


def test_insert_or_remove_a_repeat_does_not_move_its_neighbors() -> None:
    before: list[JsonValue] = list("xabcdx")
    after: list[JsonValue] = list("abcdx")
    for old, new in ((before, after), (after, before)):
        matches = match_array(old, new, ())
        assert len(matches) == len(after)
        assert all(not match.moved for match in matches)
        assert matches[-1].old_index == len(old) - 1
        assert matches[-1].new_index == len(new) - 1


def test_repeated_value_can_cost_less_as_a_removal_and_an_addition() -> None:
    matches = match_array(list("xabcdx"), list("abcdxx"), ())
    assert [(m.old_index, m.new_index) for m in matches] == [
        (1, 0),
        (2, 1),
        (3, 2),
        (4, 3),
        (5, 5),
    ]
    assert not any(m.moved for m in matches)


def test_unique_identity_does_not_fingerprint_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fingerprint(value: JsonValue) -> Fingerprint:
        assert not isinstance(value, (dict, list))
        return canonical_fingerprint(value)

    monkeypatch.setattr("jsondiffview.matching.canonical_fingerprint", fingerprint)
    matches = match_array(
        [{"id": "x", "payload": ["before"]}],
        [{"id": "x", "payload": ["after"]}],
        ("id",),
    )
    assert len(matches) == 1


def test_nested_identity_changes_keep_both_paths_across_repeat_deletions() -> None:
    old = decode_json_bytes(
        b'[0, {"id":"p", "items":[0, {"id":"c","v":1}, 0]}, 0]', "old"
    )
    new = decode_json_bytes(b'[{"id":"p", "items":[{"id":"c","v":2}, 0]}, 0]', "new")
    root = build_diff(old, new)
    parent = root.array_entries[1]
    items = parent.node.object_members[1].node
    child = items.array_entries[1]
    assert not parent.moved and not child.moved
    assert root.array_entries[0].node.status is DiffStatus.REMOVED
    assert items.array_entries[0].node.status is DiffStatus.REMOVED
    change = child.node.object_members[1].node
    assert change.status is DiffStatus.MODIFIED
    assert change.old_path == (1, "items", 1, "v")
    assert change.new_path == (0, "items", 0, "v")


def test_equal_length_stationary_choices_prefer_fixed_indexes() -> None:
    matches = match_array(list("abc"), list("cba"), ())
    assert [(m.old_index, m.new_index) for m in matches if m.moved] == [(2, 0), (0, 2)]


@pytest.mark.parametrize("repetitions", [1_000, 1_001])
def test_small_rotations_take_linear_work_on_both_sides_of_sparse_limit(
    repetitions: int,
) -> None:
    old: list[JsonValue] = list("ab" * repetitions)
    new: list[JsonValue] = list("ba" * repetitions)
    matches, stats = match_array_with_stats(old, new, ())
    assert len(matches) == len(old) - 1
    assert (matches[0].old_index, matches[0].new_index) == (0, 1)
    assert stats.strategy is AlignmentStrategy.DENSE_EXACT
    assert stats.myers_frontier_states <= 5
    assert stats.myers_equality_comparisons <= 2 * len(old) + 4
    assert not stats.exhausted


def test_repeated_subsequence_needs_no_quadratic_search() -> None:
    longer: list[JsonValue] = list("ab" * 5_000 + "x")
    shorter: list[JsonValue] = list("ba" * 1_500 + "x")
    for old, new in ((longer, shorter), (shorter, longer)):
        matches, stats = match_array_with_stats(old, new, ())
        assert len(matches) == len(shorter)
        assert not any(m.moved for m in matches)
        assert stats.strategy is AlignmentStrategy.SUBSEQUENCE_EXACT
        assert stats.myers_frontier_states == 0


def test_short_myers_probe_can_return_to_an_exact_sparse_search() -> None:
    matches, stats = match_array_with_stats(
        list("ab" * 10),
        list("ba" * 10),
        (),
        budgets=MatchingBudgets(myers_frontier_states=1),
    )
    assert len(matches) == 19
    assert stats.myers_frontier_states == 1
    assert stats.strategy is AlignmentStrategy.SPARSE_EXACT
    assert not stats.exhausted


def test_mixed_fallback_keeps_whole_runs_and_unique_indices() -> None:
    old: list[JsonValue] = list("a" * 32 + "b" * 32 + "x")
    new: list[JsonValue] = list("b" * 32 + "a" * 32 + "x")
    matches, stats = match_array_with_stats(
        old,
        new,
        (),
        budgets=MatchingBudgets(
            sparse_pairs=0, myers_frontier_states=1, fallback_run_pairs=2
        ),
    )
    assert stats.exhausted
    assert stats.strategy is AlignmentStrategy.RUN_FALLBACK
    assert stats.fallback_run_pairs == 2
    assert len(matches) == 33
    assert len({m.old_index for m in matches}) == len(matches)
    assert len({m.new_index for m in matches}) == len(matches)
    assert all(old[m.old_index] == new[m.new_index] for m in matches)
    assert not any(m.moved for m in matches)


@pytest.mark.parametrize("middle", ["c" * 40, "zq" * 20])
@pytest.mark.parametrize(("left", "right"), [(4, 4), (4, 3), (3, 4)])
def test_run_fallback_preserves_a_long_unchanged_middle(
    middle: str, left: int, right: int
) -> None:
    old: list[JsonValue] = list("x" * left + middle + "y" * right)
    new: list[JsonValue] = list("y" * right + middle + "x" * left)
    matches, stats = match_array_with_stats(
        old,
        new,
        (),
        budgets=MatchingBudgets(
            sparse_pairs=0, myers_frontier_states=1, fallback_run_pairs=3
        ),
    )
    assert stats.exhausted
    assert [(m.old_index, m.new_index) for m in matches] == [
        (left + i, right + i) for i in range(len(middle))
    ]
    assert all(not m.moved and m.evidence is None for m in matches)


def test_small_arrays_minimize_insertions_deletions_and_trusted_moves() -> None:
    cases = [
        "".join(values) for size in range(5) for values in product("abc", repeat=size)
    ]
    for old, new in product(cases, repeat=2):
        matches = match_array(list(old), list(new), ())
        additions = len(new) - len(matches)
        removals = len(old) - len(matches)
        moves = sum(m.moved for m in matches)
        assert additions + removals + moves == _minimum_cost(old, new), (old, new)


def _minimum_cost(old: str, new: str) -> int:
    """Independent quadratic oracle. Only globally unique values can move."""

    unique = {x for x in old if old.count(x) == new.count(x) == 1}
    # Start by moving all unique pairs and deleting/adding everything else.
    initial = len(old) + len(new) - len(unique)
    saved = [0] * (len(new) + 1)
    for left in old:
        row = [0]
        for j, right in enumerate(new):
            best = max(row[j], saved[j + 1])
            if left == right:
                best = max(best, saved[j] + (1 if left in unique else 2))
            row.append(best)
        saved = row
    return initial - saved[-1]
