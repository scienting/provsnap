# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of the comparison of two indexes, record sets, and snapshots.

Builds on "Index, Roots, and the Record-Set Digest" and
"Diff of Two Snapshots (Informative)" in the lock specification
(`docs/spec/lock-v1.md`).
"""

import dataclasses
import itertools
from collections.abc import Iterator

from exact_errors import raises_exactly
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.canonical import digest
from provsnap._core.diffing import (
    RecordDiff,
    RecordSetChange,
    RecordSetDiff,
    RecordSetSummary,
    SnapshotChange,
    SnapshotDiff,
    SnapshotSummary,
    compare_record_sets,
    diff_indexes,
    diff_record_sets,
    diff_snapshots,
)
from provsnap._core.errors import DuplicateRecordIdError, UnsortedIndexError
from provsnap._core.merkle import data_root, license_root

type Row = tuple[str, str, str]

RECORD_IDS = st.from_regex(r"\A[a-z0-9][a-z0-9._-]{0,3}:[!-~]{1,4}\Z")
# Few values, so that equal hashes and equal licenses are common.
DIGESTS = st.sampled_from([digest(text) for text in (b"1", b"2", b"3")])
LICENSES = st.sampled_from(["CC0-1.0", "CC-BY-4.0", "MIT"])
SCHEMAS = st.sampled_from([digest(text) for text in (b"schema 1", b"schema 2")])
NAMES = st.sampled_from(["chembl.a", "pubchem.compounds", "rcsb.entries", "rcsb.files"])


@st.composite
def index_pairs(draw: st.DrawFn) -> tuple[list[Row], list[Row]]:
    """Two sorted indexes over one pool of `_id` values, so that they overlap.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The old and the new index.
    """
    pool = draw(st.lists(RECORD_IDS, unique=True, max_size=24))

    def index() -> list[Row]:
        ids = draw(st.lists(st.sampled_from(pool), unique=True)) if pool else []
        return sorted((record_id, draw(DIGESTS), draw(LICENSES)) for record_id in ids)

    return index(), index()


def _summary(rows: list[Row], schema: str) -> RecordSetSummary:
    return RecordSetSummary(
        schema_sha256=schema,
        root_sha256=data_root([(record_id, sha) for record_id, sha, _ in rows]),
        license_root_sha256=license_root(
            [(record_id, lic) for record_id, _, lic in rows]
        ),
        records=len(rows),
    )


def _mirrored(diff: RecordDiff) -> RecordDiff:
    return dataclasses.replace(diff, added=diff.removed, removed=diff.added)


@given(index_pairs())
def test_an_index_against_itself_is_all_shared(
    pair: tuple[list[Row], list[Row]],
) -> None:
    """`diff(a, a)` shares every record and lists no other."""
    rows, _ = pair
    ids = tuple(record_id for record_id, _, _ in rows)
    assert diff_indexes(rows, rows) == RecordDiff(
        added=(), removed=(), shared=ids, changed=(), relicensed=(), license_only=()
    )


@given(index_pairs())
def test_the_diff_mirrors(pair: tuple[list[Row], list[Row]]) -> None:
    """`diff(b, a)` swaps added and removed, and keeps the rest."""
    old, new = pair
    assert diff_indexes(new, old) == _mirrored(diff_indexes(old, new))


@given(index_pairs())
def test_the_counts_add_up(pair: tuple[list[Row], list[Row]]) -> None:
    """Added plus shared is the new size, and removed plus shared the old."""
    old, new = pair
    diff = diff_indexes(old, new)
    assert len(diff.added) + len(diff.shared) == len(new) == diff.new_records
    assert len(diff.removed) + len(diff.shared) == len(old) == diff.old_records
    assert len(diff.changed) + len(diff.license_only) <= len(diff.shared)
    assert set(diff.license_only) == set(diff.relicensed) - set(diff.changed)


@given(index_pairs())
def test_the_diff_is_set_arithmetic(pair: tuple[list[Row], list[Row]]) -> None:
    """The merge agrees with a second implementation over dictionaries."""
    old, new = pair
    before = {record_id: (sha, lic) for record_id, sha, lic in old}
    after = {record_id: (sha, lic) for record_id, sha, lic in new}
    shared = sorted(before.keys() & after.keys())
    assert diff_indexes(old, new) == RecordDiff(
        added=tuple(sorted(after.keys() - before.keys())),
        removed=tuple(sorted(before.keys() - after.keys())),
        shared=tuple(shared),
        changed=tuple(i for i in shared if before[i][0] != after[i][0]),
        relicensed=tuple(i for i in shared if before[i][1] != after[i][1]),
        license_only=tuple(
            i
            for i in shared
            if before[i][0] == after[i][0] and before[i][1] != after[i][1]
        ),
    )


def _chunked(rows: list[Row], sizes: list[int]) -> Iterator[Row]:
    batches: list[list[Row]] = []
    start = 0
    for size in sizes:
        batches.append(rows[start : start + size])
        start += size
    batches.append(rows[start:])
    return itertools.chain.from_iterable(batches)


@given(
    index_pairs(),
    st.lists(st.integers(0, 6), max_size=8),
    st.lists(st.integers(0, 6), max_size=8),
)
def test_the_diff_ignores_how_the_rows_are_batched(
    pair: tuple[list[Row], list[Row]], old_sizes: list[int], new_sizes: list[int]
) -> None:
    """Rows read from batches of any sizes, empty ones too, give one result."""
    old, new = pair
    assert diff_indexes(_chunked(old, old_sizes), _chunked(new, new_sizes)) == (
        diff_indexes(old, new)
    )


@given(index_pairs(), SCHEMAS, SCHEMAS)
def test_the_change_agrees_with_the_records(
    pair: tuple[list[Row], list[Row]], old_schema: str, new_schema: str
) -> None:
    """With summaries computed from the indexes, both levels tell one story."""
    old, new = pair
    old_summary, new_summary = _summary(old, old_schema), _summary(new, new_schema)
    diff = diff_record_sets("demo.items", old_summary, new_summary, (old, new))
    assert diff.change is compare_record_sets(old_summary, new_summary)
    records = diff_indexes(old, new)
    assert diff.records == records
    data = bool(records.added or records.removed or records.changed)
    licenses = bool(records.added or records.removed or records.relicensed)
    assert (old_summary.root_sha256 != new_summary.root_sha256) is data
    assert (
        old_summary.license_root_sha256 != new_summary.license_root_sha256
    ) is licenses
    if old_schema != new_schema:
        assert diff.change is RecordSetChange.SCHEMA
    elif data:
        assert diff.change is RecordSetChange.DATA
    elif records.license_only:
        assert diff.change is RecordSetChange.LICENSE_ONLY
    else:
        assert diff.change is RecordSetChange.EQUAL


@given(index_pairs().filter(lambda pair: len(pair[0]) > 1), st.data())
def test_an_unsorted_index_is_rejected(
    pair: tuple[list[Row], list[Row]], data: st.DataObject
) -> None:
    """Two neighbors swapped, on either side, fail whatever the other holds."""
    rows, other = pair
    position = data.draw(st.integers(0, len(rows) - 2))
    swapped = list(rows)
    swapped[position], swapped[position + 1] = swapped[position + 1], swapped[position]
    unsorted = (
        f"is not sorted by _id: {rows[position][0]} follows {rows[position + 1][0]}"
    )
    with raises_exactly(UnsortedIndexError, f"the old index {unsorted}"):
        diff_indexes(swapped, other)
    with raises_exactly(UnsortedIndexError, f"the new index {unsorted}"):
        diff_indexes(other, swapped)


@given(index_pairs().filter(lambda pair: bool(pair[0])), st.data())
def test_a_repeated_id_is_rejected(
    pair: tuple[list[Row], list[Row]], data: st.DataObject
) -> None:
    """A row repeated next to itself, with any values, fails on either side."""
    rows, other = pair
    position = data.draw(st.integers(0, len(rows) - 1))
    record_id = rows[position][0]
    repeat = (record_id, data.draw(DIGESTS), data.draw(LICENSES))
    repeated = [*rows[: position + 1], repeat, *rows[position + 1 :]]
    with raises_exactly(
        DuplicateRecordIdError, f"two rows of the old index have the _id {record_id}"
    ):
        diff_indexes(repeated, other)
    with raises_exactly(
        DuplicateRecordIdError, f"two rows of the new index have the _id {record_id}"
    ):
        diff_indexes(other, repeated)


# A data root fixes the number of its leaves, so each root comes with a count.
ROOTS = st.sampled_from([(digest(bytes([count])), count) for count in range(4)])
SUMMARIES = st.builds(
    lambda schema, root, licenses: RecordSetSummary(
        schema_sha256=schema,
        root_sha256=root[0],
        license_root_sha256=licenses,
        records=root[1],
    ),
    SCHEMAS,
    ROOTS,
    DIGESTS,
)


def _snapshot_of(record_sets: dict[str, RecordSetSummary]) -> SnapshotSummary:
    # Each ID is a digest of what it covers, as in a lock, so that two
    # snapshots share an ID only when they share those members.
    names = sorted(record_sets)
    content = [
        (name, entry.schema_sha256, entry.root_sha256, entry.records)
        for name, entry in ((name, record_sets[name]) for name in names)
    ]
    licensing = [(name, record_sets[name].license_root_sha256) for name in names]
    return SnapshotSummary(
        snapshot_id=digest(repr(content).encode()),
        licensing_id=digest(repr(licensing).encode()),
        record_sets=record_sets,
    )


SNAPSHOTS = st.dictionaries(NAMES, SUMMARIES).map(_snapshot_of)


def _mirrored_snapshot(diff: SnapshotDiff) -> SnapshotDiff:
    return SnapshotDiff(
        change=diff.change,
        old_snapshot_id=diff.new_snapshot_id,
        new_snapshot_id=diff.old_snapshot_id,
        old_licensing_id=diff.new_licensing_id,
        new_licensing_id=diff.old_licensing_id,
        added=diff.removed,
        removed=diff.added,
        record_sets=tuple(
            RecordSetDiff(
                name=entry.name,
                change=entry.change,
                old=entry.new,
                new=entry.old,
                records=None,
            )
            for entry in diff.record_sets
        ),
    )


@given(SNAPSHOTS, SNAPSHOTS)
def test_the_snapshot_diff_mirrors(old: SnapshotSummary, new: SnapshotSummary) -> None:
    """`diff(b, a)` swaps the sides of `diff(a, b)`."""
    assert diff_snapshots(new, old) == _mirrored_snapshot(diff_snapshots(old, new))


@given(SNAPSHOTS, SNAPSHOTS)
def test_every_record_set_is_accounted_for_once(
    old: SnapshotSummary, new: SnapshotSummary
) -> None:
    """Each name is added, removed, or compared, and every list is sorted."""
    diff = diff_snapshots(old, new)
    compared = [entry.name for entry in diff.record_sets]
    for names in (diff.added, diff.removed, compared):
        assert list(names) == sorted(set(names))
    assert set(diff.added) | set(diff.removed) | set(compared) == (
        set(old.record_sets) | set(new.record_sets)
    )
    assert len(diff.added) + len(diff.removed) + len(compared) == len(
        set(old.record_sets) | set(new.record_sets)
    )
    assert set(diff.added) | set(compared) == set(new.record_sets)
    assert set(diff.removed) | set(compared) == set(old.record_sets)


@given(SNAPSHOTS, SNAPSHOTS)
def test_the_snapshot_change_agrees_with_the_record_sets(
    old: SnapshotSummary, new: SnapshotSummary
) -> None:
    """The two IDs and the record-set changes tell one story."""
    diff = diff_snapshots(old, new)
    changes = {entry.change for entry in diff.record_sets}
    one_sided = bool(diff.added or diff.removed)
    content = one_sided or bool(
        changes & {RecordSetChange.SCHEMA, RecordSetChange.DATA}
    )
    licensing = one_sided or bool(changes - {RecordSetChange.EQUAL})
    if diff.change is SnapshotChange.CONTENT:
        assert content
    elif diff.change is SnapshotChange.LICENSE_ONLY:
        assert not content
        assert licensing
    else:
        assert not licensing


@given(SNAPSHOTS)
def test_a_snapshot_against_itself_is_equal(snapshot: SnapshotSummary) -> None:
    """Every record set of `diff(a, a)` is equal, and none is one-sided."""
    diff = diff_snapshots(snapshot, snapshot)
    assert diff.change is SnapshotChange.EQUAL
    assert (diff.added, diff.removed) == ((), ())
    assert [entry.name for entry in diff.record_sets] == sorted(snapshot.record_sets)
    assert {entry.change for entry in diff.record_sets} <= {RecordSetChange.EQUAL}
