"""Conservative, deterministically bounded array pairing."""

from __future__ import annotations

from array import array
from bisect import bisect_left
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import pairwise

from .model import (
    AlignmentBasis,
    JsonNumber,
    JsonValue,
    MatchEvidence,
    MatchKind,
)
from .parser import Fingerprint, canonical_fingerprint

SPARSE_PAIR_BUDGET = 2_000_000
MYERS_FRONTIER_STATE_BUDGET = 2_000_000
MYERS_EQUALITY_BUDGET = 8_000_000
FALLBACK_RUN_PAIR_BUDGET = 250_000
FALLBACK_TOKEN_PRODUCT_LIMIT = 64


@dataclass(frozen=True, slots=True)
class MatchingBudgets:
    """Deterministic work limits for duplicate exact-value alignment."""

    sparse_pairs: int = SPARSE_PAIR_BUDGET
    myers_frontier_states: int = MYERS_FRONTIER_STATE_BUDGET
    myers_equalities: int = MYERS_EQUALITY_BUDGET
    fallback_run_pairs: int = FALLBACK_RUN_PAIR_BUDGET
    fallback_token_product: int = FALLBACK_TOKEN_PRODUCT_LIMIT


DEFAULT_MATCHING_BUDGETS = MatchingBudgets()


class AlignmentStrategy(StrEnum):
    """The exact or conservative path used for duplicate alignment."""

    NONE = "none"
    SUBSEQUENCE_EXACT = "subsequence_exact"
    SPARSE_EXACT = "sparse_exact"
    DENSE_EXACT = "dense_exact"
    RUN_FALLBACK = "run_fallback"
    PREFIX_SUFFIX_FALLBACK = "prefix_suffix_fallback"


@dataclass(frozen=True, slots=True)
class MatchStats:
    """Stable matcher counters exposed only to focused tests and benchmarks."""

    strategy: AlignmentStrategy = AlignmentStrategy.NONE
    sparse_candidate_pairs: int = 0
    myers_frontier_states: int = 0
    myers_equality_comparisons: int = 0
    fallback_run_pairs: int = 0
    exhausted: bool = False


@dataclass(frozen=True, slots=True)
class ArrayMatch:
    """A one-to-one array pair with alignment and trusted move evidence."""

    old_index: int
    new_index: int
    alignment_basis: AlignmentBasis
    evidence: MatchEvidence | None
    moved: bool = False


@dataclass(frozen=True, slots=True)
class _AlignmentResult:
    pairs: tuple[tuple[int, int], ...]
    stats: MatchStats


@dataclass(frozen=True, slots=True)
class _DenseResult:
    pairs: tuple[tuple[int, int], ...] | None
    frontier_states: int
    equality_comparisons: int


@dataclass(frozen=True, slots=True)
class _Run:
    token: Fingerprint
    start: int
    length: int


def match_array(
    old: list[JsonValue],
    new: list[JsonValue],
    match_keys: tuple[str, ...],
) -> tuple[ArrayMatch, ...]:
    """Pair entries conservatively and classify minimal trusted moves."""

    matches, _ = match_array_with_stats(old, new, match_keys)
    return matches


def match_array_with_stats(
    old: list[JsonValue],
    new: list[JsonValue],
    match_keys: tuple[str, ...],
    *,
    budgets: MatchingBudgets = DEFAULT_MATCHING_BUDGETS,
) -> tuple[tuple[ArrayMatch, ...], MatchStats]:
    """Run the matcher while returning deterministic work observations."""

    if not old or not new:
        return (), MatchStats()

    unmatched_old = [True] * len(old)
    unmatched_new = [True] * len(new)
    matches = _match_identities(old, new, match_keys, unmatched_old, unmatched_new)
    stats = MatchStats()
    if len(matches) < min(len(old), len(new)):
        # Identical objects tie on every identity key, so no identity pass
        # can consume one copy of a repeated value and leave another behind.
        # Only the remaining entries need full structural fingerprints.
        repeated = _match_exact(old, new, unmatched_old, unmatched_new, matches)
        if repeated:
            aligned = _align_repeats(len(old), len(new), matches, repeated, budgets)
            stats = aligned.stats
            matches.extend(
                ArrayMatch(i, j, AlignmentBasis.DUPLICATE_EXACT_SEQUENCE, None)
                for i, j in aligned.pairs
            )

    matches.sort(key=lambda match: match.new_index)
    if all(a.old_index < b.old_index for a, b in pairwise(matches)):
        return tuple(matches), stats

    stationary = _stationary_positions(matches)
    for position, match in enumerate(matches):
        if position not in stationary:
            assert match.evidence is not None
            matches[position] = replace(match, moved=True)
    return tuple(matches), stats


def _match_identities(
    old: list[JsonValue],
    new: list[JsonValue],
    match_keys: tuple[str, ...],
    unmatched_old: list[bool],
    unmatched_new: list[bool],
) -> list[ArrayMatch]:
    matches: list[ArrayMatch] = []
    if not match_keys or not any(isinstance(value, dict) for value in old):
        return matches
    for key_index, key in enumerate(match_keys):
        old_groups = _index_identity(old, unmatched_old, key)
        if not old_groups:
            continue
        new_groups = _index_identity(new, unmatched_new, key)
        higher_keys = match_keys[:key_index]
        for fingerprint, old_index in old_groups.items():
            new_index = new_groups.get(fingerprint)
            if old_index is None or new_index is None:
                continue
            old_object = old[old_index]
            assert isinstance(old_object, dict)
            if higher_keys and _has_higher_priority_conflict(
                old_object, new[new_index], higher_keys
            ):
                continue
            matches.append(
                ArrayMatch(
                    old_index,
                    new_index,
                    AlignmentBasis.IDENTITY,
                    MatchEvidence(MatchKind.IDENTITY, key, old_object[key]),
                )
            )
            unmatched_old[old_index] = False
            unmatched_new[new_index] = False
        if len(matches) == min(len(old), len(new)):
            break
    return matches


def _match_exact(
    old: list[JsonValue],
    new: list[JsonValue],
    unmatched_old: list[bool],
    unmatched_new: list[bool],
    matches: list[ArrayMatch],
) -> list[tuple[list[int], list[int]]]:
    """Pair unique exact values and collect all shared repeated values."""

    old_groups = _index_fingerprints(old, unmatched_old)
    new_groups = _index_fingerprints(new, unmatched_new)
    repeated = []
    exact = MatchEvidence(MatchKind.EXACT)
    for fingerprint, old_indexes in old_groups.items():
        new_indexes = new_groups.get(fingerprint)
        if new_indexes is None:
            continue
        if len(old_indexes) == len(new_indexes) == 1:
            matches.append(
                ArrayMatch(
                    old_indexes[0], new_indexes[0], AlignmentBasis.UNIQUE_EXACT, exact
                )
            )
        else:
            repeated.append((old_indexes, new_indexes))
    return repeated


def _is_identity_scalar(value: JsonValue) -> bool:
    return value is not None and isinstance(value, (bool, str, JsonNumber))


def _identity_fingerprint(value: JsonValue, key: str) -> Fingerprint | None:
    if not isinstance(value, dict) or key not in value:
        return None
    identity = value[key]
    if not _is_identity_scalar(identity):
        return None
    return canonical_fingerprint(identity)


def _index_identity(
    values: list[JsonValue],
    available: list[bool],
    key: str,
) -> dict[Fingerprint, int | None]:
    """Keep the sole index of each identity, or None when ambiguous."""

    result: dict[Fingerprint, int | None] = {}
    for index, value in enumerate(values):
        if not available[index]:
            continue
        fingerprint = _identity_fingerprint(value, key)
        if fingerprint is not None:
            result[fingerprint] = None if fingerprint in result else index
    return result


def _index_fingerprints(
    values: list[JsonValue],
    available: list[bool],
) -> dict[Fingerprint, list[int]]:
    result: dict[Fingerprint, list[int]] = {}
    for index, value in enumerate(values):
        if available[index]:
            result.setdefault(canonical_fingerprint(value), []).append(index)
    return result


def _has_higher_priority_conflict(
    old_item: JsonValue,
    new_item: JsonValue,
    higher_priority_keys: tuple[str, ...],
) -> bool:
    if not isinstance(old_item, dict) or not isinstance(new_item, dict):
        return False
    for key in higher_priority_keys:
        old_fingerprint = _identity_fingerprint(old_item, key)
        new_fingerprint = _identity_fingerprint(new_item, key)
        if (
            old_fingerprint is not None
            and new_fingerprint is not None
            and old_fingerprint != new_fingerprint
        ):
            return True
    return False


def _align_repeats(
    old_count: int,
    new_count: int,
    trusted: list[ArrayMatch],
    repeated: list[tuple[list[int], list[int]]],
    budgets: MatchingBudgets,
) -> _AlignmentResult:
    """Choose duplicate occurrences in context, including trusted neighbors.

    A stationary trusted pair saves one move. A stationary repeat saves both
    a deletion and an insertion. Encode these weights as one vs two tokens
    for the same bounded LCS engine. Keeping the two tokens identical also
    lets the fallback coalesce a long run of equal values.
    """

    old_labels: list[Fingerprint | None] = [None] * old_count
    new_labels: list[Fingerprint | None] = [None] * new_count
    for match in trusted:
        old_labels[match.old_index] = new_labels[match.new_index] = (
            "trusted",
            match.old_index,
        )
    for old_indexes, new_indexes in repeated:
        label = ("repeat", old_indexes[0])
        for i in old_indexes:
            old_labels[i] = label
        for j in new_indexes:
            new_labels[j] = label

    old_tokens, old_offsets = _alignment_tokens(old_labels, bool(trusted))
    new_tokens, new_offsets = _alignment_tokens(new_labels, bool(trusted))
    aligned = _align_tokens(old_tokens, new_tokens, budgets)
    pairs: list[tuple[int, int]] = []
    for i, j in aligned.pairs:
        if old_tokens[i][0] != "repeat":
            continue
        old_index, new_index = old_offsets[i], new_offsets[j]
        # Each occurrence has at most two adjacent tokens. Keep its first
        # match and skip any second match that would reuse either index.
        if pairs and (pairs[-1][0] == old_index or pairs[-1][1] == new_index):
            continue
        pairs.append((old_index, new_index))
    return _AlignmentResult(tuple(pairs), aligned.stats)


def _alignment_tokens(
    labels: list[Fingerprint | None], weighted: bool
) -> tuple[list[Fingerprint], list[int]]:
    tokens: list[Fingerprint] = []
    offsets: list[int] = []
    for index, label in enumerate(labels):
        if label is None:
            continue
        tokens.append(label)
        offsets.append(index)
        if weighted and label[0] == "repeat":
            tokens.append(label)
            offsets.append(index)
    return tokens, offsets


def _align_tokens(
    old: list[Fingerprint],
    new: list[Fingerprint],
    budgets: MatchingBudgets,
) -> _AlignmentResult:
    prefix = 0
    common_limit = min(len(old), len(new))
    while prefix < common_limit and old[prefix] == new[prefix]:
        prefix += 1

    old_end = len(old)
    new_end = len(new)
    while (
        old_end > prefix and new_end > prefix and old[old_end - 1] == new[new_end - 1]
    ):
        old_end -= 1
        new_end -= 1

    pairs = [(i, i) for i in range(prefix)]
    if old_end > prefix and new_end > prefix:
        interior = _align_interior(old[prefix:old_end], new[prefix:new_end], budgets)
        pairs.extend((prefix + i, prefix + j) for i, j in interior.pairs)
        stats = interior.stats
    else:
        stats = MatchStats(strategy=AlignmentStrategy.PREFIX_SUFFIX_FALLBACK)
    pairs.extend((old_end + i, new_end + i) for i in range(len(old) - old_end))
    return _AlignmentResult(tuple(pairs), stats)


def _subsequence_pairs(
    old: list[Fingerprint], new: list[Fingerprint]
) -> tuple[tuple[int, int], ...] | None:
    """Find a pure insertion or deletion before trying bounded LCS searches."""

    old_is_longer = len(old) > len(new)
    longer, shorter = (old, new) if old_is_longer else (new, old)
    if not shorter:
        return ()
    selected: list[tuple[int, int]] = []
    for index, token in enumerate(longer):
        offset = len(selected)
        if len(longer) - index < len(shorter) - offset:
            return None
        if token == shorter[offset]:
            selected.append((index, offset) if old_is_longer else (offset, index))
            if len(selected) == len(shorter):
                return tuple(selected)
    return None


def _align_interior(
    old: list[Fingerprint],
    new: list[Fingerprint],
    budgets: MatchingBudgets,
) -> _AlignmentResult:
    if len(old) != len(new):
        contained = _subsequence_pairs(old, new)
        if contained is not None:
            return _AlignmentResult(
                contained, MatchStats(strategy=AlignmentStrategy.SUBSEQUENCE_EXACT)
            )

    candidates = _candidate_pair_count(old, new, budgets.sparse_pairs)
    can_use_sparse = candidates <= budgets.sparse_pairs
    linear_work = len(old) + len(new)
    dense = _DenseResult(None, 0, 0)
    if not can_use_sparse or candidates > linear_work:
        # A small rotation of a repetitive array has very few edits but
        # potentially millions of equal pairs. If the sparse search fits,
        # spend at most linear work probing Myers before committing to it.
        probe = budgets
        if can_use_sparse:
            probe = replace(
                budgets,
                myers_frontier_states=min(budgets.myers_frontier_states, linear_work),
                myers_equalities=min(budgets.myers_equalities, 2 * linear_work),
            )
        dense = _bounded_myers_pairs(old, new, probe)
    stats = MatchStats(
        sparse_candidate_pairs=candidates,
        myers_frontier_states=dense.frontier_states,
        myers_equality_comparisons=dense.equality_comparisons,
    )
    if dense.pairs is not None:
        return _AlignmentResult(
            dense.pairs, replace(stats, strategy=AlignmentStrategy.DENSE_EXACT)
        )
    if can_use_sparse:
        return _AlignmentResult(
            _sparse_lcs_pairs(old, new),
            replace(stats, strategy=AlignmentStrategy.SPARSE_EXACT),
        )

    pairs, run_pairs, used_runs = _fallback_pairs(old, new, budgets)
    return _AlignmentResult(
        pairs,
        replace(
            stats,
            strategy=(
                AlignmentStrategy.RUN_FALLBACK
                if used_runs
                else AlignmentStrategy.PREFIX_SUFFIX_FALLBACK
            ),
            fallback_run_pairs=run_pairs,
            exhausted=True,
        ),
    )


def _candidate_pair_count(
    old_tokens: Sequence[Fingerprint],
    new_tokens: Sequence[Fingerprint],
    limit: int,
) -> int:
    old_counts = Counter(old_tokens)
    new_counts = Counter(new_tokens)
    total = 0
    for token, old_count in old_counts.items():
        total += old_count * new_counts.get(token, 0)
        if total > limit:
            return limit + 1
    return total


def _sparse_lcs_pairs(
    old_tokens: Sequence[Fingerprint],
    new_tokens: Sequence[Fingerprint],
    *,
    allowed_tokens: set[Fingerprint] | None = None,
) -> tuple[tuple[int, int], ...]:
    """Return an exact LCS with old-tuple then new-tuple lexical ties."""

    if not old_tokens or not new_tokens:
        return ()
    new_positions: dict[Fingerprint, list[int]] = {}
    for new_index, token in enumerate(new_tokens):
        if allowed_tokens is None or token in allowed_tokens:
            new_positions.setdefault(token, []).append(new_index)

    starts = array("I", [0])
    candidates = array("I")
    for token in old_tokens:
        if allowed_tokens is None or token in allowed_tokens:
            candidates.extend(new_positions.get(token, ()))
        starts.append(len(candidates))
    if not candidates:
        return ()

    lengths = array("I", [0]) * len(candidates)
    # Work backwards over old positions. Within one old position the
    # reversed new ranks decrease, so they can never extend one another.
    # Tails of increasing subsequences give the exact suffix length for
    # each candidate in one binary search, without a second update pass.
    tails: list[int] = []
    for old_index in range(len(old_tokens) - 1, -1, -1):
        for candidate_index in range(starts[old_index], starts[old_index + 1]):
            rank = len(new_tokens) - candidates[candidate_index]
            slot = bisect_left(tails, rank)
            if slot == len(tails):
                tails.append(rank)
            else:
                tails[slot] = rank
            lengths[candidate_index] = slot + 1

    selected: list[tuple[int, int]] = []
    remaining = len(tails)
    last_new = -1
    for old_index in range(len(old_tokens)):
        for candidate_index in range(starts[old_index], starts[old_index + 1]):
            new_index = candidates[candidate_index]
            if new_index <= last_new or lengths[candidate_index] < remaining:
                continue
            selected.append((old_index, new_index))
            last_new = new_index
            remaining -= 1
            break
        if remaining == 0:
            break
    return tuple(selected)


def _fenwick_query(tree: array[int], index: int) -> int:
    result = 0
    while index > 0:
        result = max(result, tree[index])
        index -= index & -index
    return result


def _fenwick_update(tree: array[int], index: int, value: int) -> None:
    while index < len(tree):
        if value > tree[index]:
            tree[index] = value
        index += index & -index


def _bounded_myers_pairs(
    old_tokens: Sequence[Fingerprint],
    new_tokens: Sequence[Fingerprint],
    budgets: MatchingBudgets,
) -> _DenseResult:
    """Complete Myers alignment or a fully discarded over-budget result."""

    old_count = len(old_tokens)
    new_count = len(new_tokens)
    trace: list[array[int]] = []
    frontier_states = 0
    equality_comparisons = 0

    for distance in range(old_count + new_count + 1):
        previous = trace[-1] if trace else None
        row = array("q", [0]) * (distance + 1)
        for offset, diagonal in enumerate(range(-distance, distance + 1, 2)):
            if frontier_states >= budgets.myers_frontier_states:
                return _DenseResult(None, frontier_states, equality_comparisons)
            frontier_states += 1

            if distance == 0:
                old_index = 0
            elif diagonal == -distance:
                assert previous is not None
                old_index = previous[offset]
            elif diagonal == distance:
                assert previous is not None
                old_index = previous[offset - 1] + 1
            else:
                assert previous is not None
                advance_old = previous[offset - 1] + 1
                advance_new = previous[offset]
                old_index = advance_new if advance_new > advance_old else advance_old
            new_index = old_index - diagonal

            while old_index < old_count and new_index < new_count:
                if equality_comparisons >= budgets.myers_equalities:
                    return _DenseResult(None, frontier_states, equality_comparisons)
                equality_comparisons += 1
                if old_tokens[old_index] != new_tokens[new_index]:
                    break
                old_index += 1
                new_index += 1
            row[offset] = old_index
            if old_index >= old_count and new_index >= new_count:
                trace.append(row)
                return _DenseResult(
                    _backtrack_myers(trace, old_count, new_count),
                    frontier_states,
                    equality_comparisons,
                )
        trace.append(row)

    raise AssertionError("Myers search failed to reach its finite terminal state")


def _backtrack_myers(
    trace: list[array[int]],
    old_count: int,
    new_count: int,
) -> tuple[tuple[int, int], ...]:
    old_index = old_count
    new_index = new_count
    pairs: list[tuple[int, int]] = []

    for distance in range(len(trace) - 1, 0, -1):
        diagonal = old_index - new_index
        offset = (diagonal + distance) // 2
        previous = trace[distance - 1]
        if diagonal == -distance:
            advance_new = True
        elif diagonal == distance:
            advance_new = False
        else:
            advance_old_x = previous[offset - 1] + 1
            advance_new_x = previous[offset]
            # On ties, remove from old at the end of the path. This keeps
            # the earlier old occurrence when both rotations are optimal.
            advance_new = advance_new_x > advance_old_x

        previous_diagonal = diagonal + 1 if advance_new else diagonal - 1
        previous_offset = (previous_diagonal + distance - 1) // 2
        previous_old = previous[previous_offset]
        previous_new = previous_old - previous_diagonal
        snake_old = previous_old if advance_new else previous_old + 1
        snake_new = previous_new + 1 if advance_new else previous_new

        while old_index > snake_old and new_index > snake_new:
            old_index -= 1
            new_index -= 1
            pairs.append((old_index, new_index))
        old_index = previous_old
        new_index = previous_new

    while old_index > 0 and new_index > 0:
        old_index -= 1
        new_index -= 1
        pairs.append((old_index, new_index))
    pairs.reverse()
    return tuple(pairs)


def _fallback_pairs(
    old_tokens: Sequence[Fingerprint],
    new_tokens: Sequence[Fingerprint],
    budgets: MatchingBudgets,
) -> tuple[tuple[tuple[int, int], ...], int, bool]:
    old_runs = _runs(old_tokens)
    new_runs = _runs(new_tokens)
    old_by_token: dict[Fingerprint, list[int]] = {}
    new_by_token: dict[Fingerprint, list[int]] = {}
    for index, run in enumerate(old_runs):
        old_by_token.setdefault(run.token, []).append(index)
    for index, run in enumerate(new_runs):
        new_by_token.setdefault(run.token, []).append(index)

    run_pair_count = 0
    for token, old_indexes in old_by_token.items():
        run_pair_count += len(old_indexes) * len(new_by_token.get(token, ()))
        if run_pair_count > budgets.fallback_run_pairs:
            run_pair_count = budgets.fallback_run_pairs + 1
            break

    if run_pair_count <= budgets.fallback_run_pairs:
        allowed_tokens = set(old_by_token) & set(new_by_token)
    else:
        groups: list[tuple[int, int, int, Fingerprint]] = []
        for token, old_indexes in old_by_token.items():
            new_indexes = new_by_token.get(token)
            if not new_indexes:
                continue
            product = len(old_indexes) * len(new_indexes)
            if product <= budgets.fallback_token_product:
                groups.append((product, old_indexes[0], new_indexes[0], token))
        groups.sort(key=lambda item: item[:3])
        allowed_tokens = set()
        admitted = 0
        for product, _old_first, _new_first, token in groups:
            if admitted + product > budgets.fallback_run_pairs:
                break
            admitted += product
            allowed_tokens.add(token)

    old_run_tokens = [run.token for run in old_runs]
    new_run_tokens = [run.token for run in new_runs]
    matched_runs = _sparse_lcs_pairs(
        old_run_tokens,
        new_run_tokens,
        allowed_tokens=allowed_tokens,
    )
    result: list[tuple[int, int]] = []
    previous_old = 0
    previous_new = 0
    for old_run_index, new_run_index in matched_runs:
        old_run = old_runs[old_run_index]
        new_run = new_runs[new_run_index]
        result.extend(
            _edge_pairs(
                old_tokens,
                new_tokens,
                previous_old,
                old_run.start,
                previous_new,
                new_run.start,
            )
        )
        length = min(old_run.length, new_run.length)
        result.extend(
            (old_run.start + offset, new_run.start + offset) for offset in range(length)
        )
        previous_old = old_run.start + length
        previous_new = new_run.start + length
    result.extend(
        _edge_pairs(
            old_tokens,
            new_tokens,
            previous_old,
            len(old_tokens),
            previous_new,
            len(new_tokens),
        )
    )
    # A single short run can tie a long unchanged middle. Also try aligning
    # the ends and the first/last run boundaries, even when the run budget
    # excluded every occurrence of a common token.
    shifts = [0, len(new_tokens) - len(old_tokens)]
    if len(old_runs) > 1 and len(new_runs) > 1:
        shifts.append(new_runs[1].start - old_runs[1].start)
        shifts.append(new_runs[-1].start - old_runs[-1].start)
    pairs = _prefer_longer_diagonal(old_tokens, new_tokens, result, shifts)
    return pairs, run_pair_count, bool(matched_runs)


def _prefer_longer_diagonal(
    old: Sequence[Fingerprint],
    new: Sequence[Fingerprint],
    pairs: list[tuple[int, int]],
    shifts: list[int],
) -> tuple[tuple[int, int], ...]:
    """Keep the run alignment on ties. Only materialize a better alternative."""

    best = len(pairs)
    chosen: tuple[int, range] | None = None
    for shift in dict.fromkeys(shifts):
        overlap = range(max(0, -shift), min(len(old), len(new) - shift))
        if len(overlap) <= best:
            continue
        count = sum(old[i] == new[i + shift] for i in overlap)
        if count > best:
            chosen = shift, overlap
            best = count
    if chosen is None:
        return tuple(pairs)
    shift, overlap = chosen
    return tuple((i, i + shift) for i in overlap if old[i] == new[i + shift])


def _runs(tokens: Sequence[Fingerprint]) -> list[_Run]:
    if not tokens:
        return []
    result: list[_Run] = []
    start = 0
    for index in range(1, len(tokens) + 1):
        if index < len(tokens) and tokens[index] == tokens[start]:
            continue
        result.append(_Run(tokens[start], start, index - start))
        start = index
    return result


def _edge_pairs(
    old_tokens: Sequence[Fingerprint],
    new_tokens: Sequence[Fingerprint],
    old_start: int,
    old_end: int,
    new_start: int,
    new_end: int,
) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    while (
        old_start < old_end
        and new_start < new_end
        and old_tokens[old_start] == new_tokens[new_start]
    ):
        result.append((old_start, new_start))
        old_start += 1
        new_start += 1

    suffix: list[tuple[int, int]] = []
    while (
        old_start < old_end
        and new_start < new_end
        and old_tokens[old_end - 1] == new_tokens[new_end - 1]
    ):
        old_end -= 1
        new_end -= 1
        suffix.append((old_end, new_end))
    result.extend(reversed(suffix))
    return result


def _stationary_positions(matches: list[ArrayMatch]) -> set[int]:
    """Minimize trusted moves while keeping duplicate alignments stationary.

    Evidence-less pairs are already monotone. They must all belong to the
    stationary backbone: dropping one from an ordinary LIS and then suppressing
    its move would silently leave crossing pairs marked unchanged. Each such
    pair therefore bounds an independent LIS problem on the trusted matches
    between it and the previous anchor. Total work remains O(k log k).
    """

    stationary: set[int] = set()
    gap_start = 0
    lower_old = -1
    anchors = [
        position for position, match in enumerate(matches) if match.evidence is None
    ]
    if not anchors:
        return _best_lis_positions(matches)
    for anchor in (*anchors, len(matches)):
        upper_old = matches[anchor].old_index if anchor < len(matches) else None
        candidates = [
            position
            for position in range(gap_start, anchor)
            if matches[position].old_index > lower_old
            and (upper_old is None or matches[position].old_index < upper_old)
        ]
        if candidates:
            selected = _best_lis_positions(
                [matches[position] for position in candidates]
            )
            stationary.update(candidates[position] for position in selected)
        if upper_old is not None:
            stationary.add(anchor)
            lower_old = upper_old
        gap_start = anchor + 1
    return stationary


def _best_lis_positions(matches: list[ArrayMatch]) -> set[int]:
    """Maximize length, then fixed indexes, then prefer earlier old indexes."""

    size = len(matches)
    if size < 2:
        return set(range(size))
    old_order = sorted(range(size), key=lambda position: matches[position].old_index)
    ranks = [0] * size
    for rank, position in enumerate(reversed(old_order), start=1):
        ranks[position] = rank

    # One extra stationary entry outweighs every possible fixed-index tie.
    # Prefer keeping an entry in place over reporting a move to itself.
    unit = size + 1
    fenwick = array("Q", [0]) * (size + 1)
    scores = [0] * size
    for position in range(size - 1, -1, -1):
        rank = ranks[position]
        match = matches[position]
        weight = unit + (match.old_index == match.new_index)
        scores[position] = weight + _fenwick_query(fenwick, rank - 1)
        _fenwick_update(fenwick, rank, scores[position])

    remaining = max(scores)
    stationary: set[int] = set()
    last_position = -1
    for position in old_order:
        if position <= last_position or scores[position] < remaining:
            continue
        stationary.add(position)
        last_position = position
        match = matches[position]
        remaining -= unit + (match.old_index == match.new_index)
        if remaining == 0:
            break
    return stationary
