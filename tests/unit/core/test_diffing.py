# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the comparison of two snapshots, record sets, and indexes.

Builds on "Index, Roots, and the Record-Set Digest", "Sensitivity", and
"Diff of Two Snapshots (Informative)" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0017.
"""

import copy
import dataclasses
import pickle
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from types import CodeType, MappingProxyType
from typing import Any

import pytest
from exact_errors import raises_exactly, untyped
from lock_v1_vectors import load_vectors

from provsnap._core import diffing
from provsnap._core.canonical import MAX_INTEGER, digest, licensing_id, snapshot_id
from provsnap._core.diffing import (
    IndexDiffCounts,
    IndexRow,
    IndexSummary,
    RecordDiff,
    RecordSetChange,
    RecordSetDiff,
    RecordSetSummary,
    SnapshotChange,
    SnapshotDiff,
    SnapshotSummary,
    check_index,
    compare_record_sets,
    count_index_diff,
    diff_indexes,
    diff_record_sets,
    diff_snapshots,
    read_index,
)
from provsnap._core.errors import (
    DuplicateRecordIdError,
    IndexLockMismatchError,
    InternalError,
    InvalidRecordIdError,
    InvalidRecordValueError,
    LicensingIdMismatchError,
    NullNotAllowedError,
    ProvsnapError,
    SnapshotIdMismatchError,
    TypeMismatchError,
    UnsortedIndexError,
)
from provsnap._core.merkle import data_root, license_root

VECTORS = {vector["id"]: vector for vector in load_vectors()}

A, B, C = (digest(text) for text in (b"a", b"b", b"c"))
D1, D2, D3 = (digest(text) for text in (b"1", b"2", b"3"))
S1, S2 = (digest(text) for text in (b"schema 1", b"schema 2"))
R1, R2 = (digest(text) for text in (b"root 1", b"root 2"))
L1, L2 = (digest(text) for text in (b"licenses 1", b"licenses 2"))


def _summary(
    schema: str = S1, root: str = R1, licenses: str = L1, records: int = 0
) -> RecordSetSummary:
    return RecordSetSummary(
        schema_sha256=schema,
        root_sha256=root,
        license_root_sha256=licenses,
        records=records,
    )


def _summary_of(rows: list[tuple[str, str, str]], schema: str = S1) -> RecordSetSummary:
    return RecordSetSummary(
        schema_sha256=schema,
        root_sha256=data_root([(record_id, sha) for record_id, sha, _ in rows]),
        license_root_sha256=license_root(
            [(record_id, lic) for record_id, _, lic in rows]
        ),
        records=len(rows),
    )


def _snapshot(
    record_sets: dict[str, RecordSetSummary],
    snapshot: str = A,
    licensing: str = B,
) -> SnapshotSummary:
    return SnapshotSummary(
        snapshot_id=snapshot, licensing_id=licensing, record_sets=record_sets
    )


def _records(**members: tuple[str, ...]) -> RecordDiff:
    lists = dict.fromkeys(
        ("added", "removed", "shared", "changed", "relicensed", "license_only"), ()
    )
    return RecordDiff(**{**lists, **members})


def _entry(
    name: str,
    change: RecordSetChange,
    old: RecordSetSummary,
    new: RecordSetSummary,
    records: RecordDiff | None = None,
) -> RecordSetDiff:
    return RecordSetDiff(name=name, change=change, old=old, new=new, records=records)


def test_the_record_set_changes_are_closed() -> None:
    """Four kinds, in their order of precedence."""
    assert [(member.name, member.value) for member in RecordSetChange] == [
        ("SCHEMA", "schema"),
        ("DATA", "data"),
        ("LICENSE_ONLY", "license_only"),
        ("EQUAL", "equal"),
    ]


def test_the_snapshot_changes_are_closed() -> None:
    """Three kinds, one for each combination of IDs that can occur."""
    assert [(member.name, member.value) for member in SnapshotChange] == [
        ("EQUAL", "equal"),
        ("LICENSE_ONLY", "license_only"),
        ("CONTENT", "content"),
    ]


def test_the_sizes_of_rows_and_pairs() -> None:
    """An index row has three columns, and a pair of indexes two."""
    assert diffing._ROW_SIZE == 3  # noqa: SLF001 - a constant under test
    assert diffing._PAIR_SIZE == 2  # noqa: SLF001 - a constant under test


def test_the_members_that_each_id_covers() -> None:
    """`content` holds the schema, data root, and count; `licensing` the rest."""
    assert diffing._CONTENT_MEMBERS == ("schema_sha256", "root_sha256", "records")  # noqa: SLF001 - a constant under test
    assert diffing._LICENSING_MEMBERS == ("license_root_sha256",)  # noqa: SLF001 - a constant under test
    members = {field.name for field in dataclasses.fields(RecordSetSummary)}
    assert members == {*diffing._CONTENT_MEMBERS, *diffing._LICENSING_MEMBERS}  # noqa: SLF001 - constants under test


def test_an_index_is_checked_by_its_count_then_its_roots() -> None:
    """The three members that an index gives, in the order they are checked."""
    assert diffing._INDEX_MEMBERS == ("records", "root_sha256", "license_root_sha256")  # noqa: SLF001 - a constant under test
    fields = [field.name for field in dataclasses.fields(IndexSummary)]
    assert fields == list(diffing._INDEX_MEMBERS)  # noqa: SLF001 - a constant under test


RECORD_SET_CHANGES = [
    # schema differs, data differs, licenses differ, change
    (False, False, False, RecordSetChange.EQUAL),
    (False, False, True, RecordSetChange.LICENSE_ONLY),
    (False, True, False, RecordSetChange.DATA),
    (False, True, True, RecordSetChange.DATA),
    (True, False, False, RecordSetChange.SCHEMA),
    (True, False, True, RecordSetChange.SCHEMA),
    (True, True, False, RecordSetChange.SCHEMA),
    (True, True, True, RecordSetChange.SCHEMA),
]
"""Every combination of the three digests, and the change it names."""


@pytest.mark.parametrize(("schema", "data", "licenses", "expected"), RECORD_SET_CHANGES)
def test_every_combination_of_digests_names_one_change(
    *, schema: bool, data: bool, licenses: bool, expected: RecordSetChange
) -> None:
    """The schema comes first, then the data, then the licenses."""
    old = _summary(S1, R1, L1, 2)
    new = _summary(S2 if schema else S1, R2 if data else R1, L2 if licenses else L1, 3)
    assert compare_record_sets(old, new) is expected
    assert compare_record_sets(new, old) is expected
    assert (old.digest == new.digest) is (expected is RecordSetChange.EQUAL)


SNAPSHOT_CHANGES = [
    # snapshot IDs differ, licensing IDs differ, change
    (False, False, SnapshotChange.EQUAL),
    (False, True, SnapshotChange.LICENSE_ONLY),
    (True, False, SnapshotChange.CONTENT),
    (True, True, SnapshotChange.CONTENT),
]
"""Every combination of the two IDs, and the change it names."""


@pytest.mark.parametrize(("snapshot", "licensing", "expected"), SNAPSHOT_CHANGES)
def test_every_combination_of_ids_names_one_change(
    *, snapshot: bool, licensing: bool, expected: SnapshotChange
) -> None:
    """Another snapshot ID is a change of content, whatever the licensing ID."""
    old = _snapshot({}, A, B)
    new = _snapshot({}, C if snapshot else A, C if licensing else B)
    assert diff_snapshots(old, new).change is expected
    assert diff_snapshots(new, old).change is expected


def test_the_record_set_digest_is_that_of_its_vector() -> None:
    """The known-answer vector `record-set-digest-entries`."""
    vector = VECTORS["record-set-digest-entries"]
    summary = RecordSetSummary(**vector["input"], records=2)
    assert summary.digest == vector["sha256"]


@pytest.mark.parametrize(
    "member", ["schema_sha256", "root_sha256", "license_root_sha256"]
)
@pytest.mark.parametrize("value", [None, A.upper(), A.removeprefix("sha256:"), 7])
def test_a_summary_holds_digest_strings(member: str, value: object) -> None:
    """Each of the three digests is checked."""
    members: dict[str, Any] = {
        "schema_sha256": S1,
        "root_sha256": R1,
        "license_root_sha256": L1,
        "records": 0,
    }
    members[member] = value
    message = f"{member} must be a digest string, not {value!r}"
    with raises_exactly(InternalError, message):
        RecordSetSummary(**members)


@pytest.mark.parametrize("records", [-1, MAX_INTEGER + 1, True, 1.0, "1", None])
def test_a_record_count_is_an_integer_of_a_lock(records: object) -> None:
    """From 0 to 2^53 - 1, and a bool is not an integer."""
    message = f"records must be an integer from 0 to 2^53 - 1, not {records!r}"
    with raises_exactly(InternalError, message):
        _summary(records=untyped(records))


@pytest.mark.parametrize("records", [0, 1, MAX_INTEGER])
def test_the_record_count_takes_both_ends_of_its_range(records: int) -> None:
    """Zero records and the largest integer are both counts."""
    assert _summary(records=records).records == records


def test_every_structure_takes_its_members_by_name() -> None:
    """Members of one type in a row are never given by position."""
    with pytest.raises(TypeError):
        IndexSummary(0, R1, L1)  # ty: ignore[missing-argument, too-many-positional-arguments]
    with pytest.raises(TypeError):
        RecordSetSummary(S1, R1, L1, 0)  # ty: ignore[missing-argument, too-many-positional-arguments]
    with pytest.raises(TypeError):
        SnapshotSummary(A, B, {})  # ty: ignore[missing-argument, too-many-positional-arguments]
    with pytest.raises(TypeError):
        RecordDiff((), (), (), (), (), ())  # ty: ignore[missing-argument, too-many-positional-arguments]
    with pytest.raises(TypeError):
        RecordSetDiff("a.b", RecordSetChange.EQUAL, _summary(), _summary(), None)  # ty: ignore[missing-argument, too-many-positional-arguments]


@pytest.mark.parametrize("member", ["snapshot_id", "licensing_id"])
@pytest.mark.parametrize("value", [None, A.upper(), "sha256:", 1])
def test_a_snapshot_summary_holds_two_ids(member: str, value: object) -> None:
    """Both IDs are digest strings."""
    members: dict[str, Any] = {"snapshot_id": A, "licensing_id": B, "record_sets": {}}
    members[member] = value
    with raises_exactly(
        InternalError, f"{member} must be a digest string, not {value!r}"
    ):
        SnapshotSummary(**members)


def test_the_record_sets_of_a_snapshot_are_a_mapping() -> None:
    """A list of summaries does not name them."""
    with raises_exactly(
        InternalError, "expected a mapping of record-set summaries, not list"
    ):
        _snapshot(untyped([_summary()]))


@pytest.mark.parametrize("name", ["rcsb", "Rcsb.entries", "rcsb.entries ", "", 7, None])
def test_a_record_set_is_named_by_the_record_set_name_grammar(name: object) -> None:
    """`<source id>.<short name>`, as a string."""
    with raises_exactly(InternalError, f"{name!r} is not a record-set name"):
        _snapshot(untyped({name: _summary()}))


def test_a_record_set_of_a_snapshot_is_a_summary() -> None:
    """A bare digest is not a summary."""
    with raises_exactly(InternalError, "expected a RecordSetSummary, not str"):
        _snapshot(untyped({"rcsb.entries": R1}))


def test_a_snapshot_summary_keeps_a_read_only_copy() -> None:
    """A later change to the caller's mapping does not reach the summary."""
    record_sets = {"rcsb.entries": _summary()}
    summary = _snapshot(record_sets)
    record_sets["rcsb.files"] = _summary()
    assert list(summary.record_sets) == ["rcsb.entries"]
    with pytest.raises(TypeError):
        summary.record_sets["rcsb.files"] = _summary()  # ty: ignore[invalid-assignment]


def test_a_snapshot_summary_hashes_by_value() -> None:
    """The order in which the caller named the record sets does not matter."""
    forward = _snapshot({"rcsb.entries": _summary(), "chembl.a": _summary(S2)})
    backward = _snapshot({"chembl.a": _summary(S2), "rcsb.entries": _summary()})
    assert list(forward.record_sets) == ["chembl.a", "rcsb.entries"]
    assert forward == backward
    assert hash(forward) == hash(backward)
    for other in (
        _snapshot({"rcsb.entries": _summary(), "chembl.a": _summary(S2)}, C),
        _snapshot({"rcsb.entries": _summary(), "chembl.a": _summary(S2)}, A, C),
        _snapshot({"rcsb.entries": _summary(), "chembl.a": _summary(S1)}),
        _snapshot({"rcsb.entries": _summary()}),
    ):
        assert other != forward
        assert hash(other) != hash(forward)


def test_a_snapshot_summary_pickles_and_copies() -> None:
    """A copy is equal, hashes alike, and is read-only again."""
    summary = _snapshot({"rcsb.entries": _summary(), "chembl.a": _summary(S2)})
    for copied in (pickle.loads(pickle.dumps(summary)), copy.deepcopy(summary)):  # noqa: S301 - bytes this test wrote
        assert copied == summary
        assert hash(copied) == hash(summary)
        assert type(copied.record_sets) is MappingProxyType
        assert list(copied.record_sets) == ["chembl.a", "rcsb.entries"]


@pytest.mark.parametrize(
    ("value", "member"),
    [
        (IndexSummary(records=0, root_sha256=R1, license_root_sha256=L1), "records"),
        (_summary(), "records"),
        (_snapshot({}), "snapshot_id"),
        (_records(), "added"),
        (_entry("a.b", RecordSetChange.EQUAL, _summary(), _summary()), "name"),
        (diff_snapshots(_snapshot({}), _snapshot({})), "change"),
    ],
)
def test_every_structure_is_frozen(value: object, member: str) -> None:
    """No member of a summary or of a result can be replaced."""
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(value, member, None)


OLD = [
    ("a:1", D1, "CC0-1.0"),
    ("a:2", D1, "CC0-1.0"),
    ("a:3", D1, "CC0-1.0"),
    ("a:4", D1, "CC0-1.0"),
    ("a:6", D1, "CC0-1.0"),
]
NEW = [
    ("a:0", D1, "CC0-1.0"),
    ("a:2", D1, "CC0-1.0"),
    ("a:3", D2, "CC0-1.0"),
    ("a:4", D1, "MIT"),
    ("a:5", D1, "CC0-1.0"),
    ("a:6", D3, "MIT"),
]


def test_the_diff_lists_every_kind_of_difference() -> None:
    """Added, removed, shared, changed, relicensed, and license-only, each sorted.

    `a:6` changed both its record hash and its license.
    """
    diff = diff_indexes(OLD, NEW)
    assert diff == RecordDiff(
        added=("a:0", "a:5"),
        removed=("a:1",),
        shared=("a:2", "a:3", "a:4", "a:6"),
        changed=("a:3", "a:6"),
        relicensed=("a:4", "a:6"),
        license_only=("a:4",),
    )
    assert (diff.old_records, diff.new_records) == (5, 6)


def test_the_diff_reversed_swaps_added_and_removed() -> None:
    """The other direction of the same two indexes."""
    assert diff_indexes(NEW, OLD) == RecordDiff(
        added=("a:1",),
        removed=("a:0", "a:5"),
        shared=("a:2", "a:3", "a:4", "a:6"),
        changed=("a:3", "a:6"),
        relicensed=("a:4", "a:6"),
        license_only=("a:4",),
    )


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ([], [], _records()),
        (OLD, [], _records(removed=("a:1", "a:2", "a:3", "a:4", "a:6"))),
        ([], OLD, _records(added=("a:1", "a:2", "a:3", "a:4", "a:6"))),
        (OLD[:2], OLD[3:], _records(added=("a:4", "a:6"), removed=("a:1", "a:2"))),
        (OLD[3:], OLD[:2], _records(added=("a:1", "a:2"), removed=("a:4", "a:6"))),
    ],
    ids=["both-empty", "new-empty", "old-empty", "old-first", "new-first"],
)
def test_an_index_that_ends_first(
    old: list[IndexRow], new: list[IndexRow], expected: RecordDiff
) -> None:
    """The rest of the other index is all added or all removed."""
    assert diff_indexes(old, new) == expected


def test_an_index_against_itself_is_all_shared() -> None:
    """The same rows on both sides."""
    assert diff_indexes(OLD, OLD) == _records(
        shared=("a:1", "a:2", "a:3", "a:4", "a:6")
    )


def test_ids_are_compared_in_byte_order() -> None:
    """`a:10` sorts before `a:2`, and `a:B` before `a:a`."""
    old = [("a:10", D1, "MIT"), ("a:B", D1, "MIT")]
    new = [("a:2", D1, "MIT"), ("a:a", D1, "MIT")]
    assert diff_indexes(old, new) == _records(
        added=("a:2", "a:a"), removed=("a:10", "a:B")
    )


def test_the_indexes_may_be_iterators_read_once() -> None:
    """Generators over batches give the result of the lists."""

    def batches(rows: list[tuple[str, str, str]]) -> Iterator[tuple[str, str, str]]:
        for start in range(0, len(rows), 2):
            yield from rows[start : start + 2]

    assert diff_indexes(batches(OLD), batches(NEW)) == diff_indexes(OLD, NEW)


def test_one_iterator_cannot_be_both_indexes() -> None:
    """Each side would consume the rows of the other, and the diff would lie."""
    rows = iter(OLD)
    message = "the old and the new index are one iterator, which each would consume"
    with raises_exactly(InternalError, message):
        diff_indexes(rows, rows)
    assert next(rows) == OLD[0]


@pytest.mark.parametrize("side", ["old", "new"])
@pytest.mark.parametrize(
    ("row", "error", "message"),
    [
        (
            ["a:7", D1, "MIT"],
            InternalError,
            "expected an index row as a triple, not list",
        ),
        (("a:7", D1), InternalError, "expected an index row as a triple, not tuple"),
        (
            ("a:7", D1, "MIT", D1),
            InternalError,
            "expected an index row as a triple, not tuple",
        ),
        ((None, D1, "MIT"), NullNotAllowedError, "an _id is never null"),
        ((7, D1, "MIT"), TypeMismatchError, "expected a string as an _id, not int"),
        (
            ("A:7", D1, "MIT"),
            InvalidRecordIdError,
            (
                "'A:7' is not an _id: at most 255 ASCII characters, a prefix of"
                " a-z, 0-9, ., _, -, a colon, and printable characters with no space"
            ),
        ),
        (
            ("a:7", None, "MIT"),
            InvalidRecordValueError,
            "a:7: _record_sha256 None is not a digest string",
        ),
        (
            ("a:7", D1.upper(), "MIT"),
            InvalidRecordValueError,
            f"a:7: _record_sha256 {D1.upper()!r} is not a digest string",
        ),
        (
            ("a:7", D1, None),
            InvalidRecordValueError,
            "a:7: _license None is not a license ID",
        ),
        (
            ("a:7", D1, "CC BY"),
            InvalidRecordValueError,
            "a:7: _license 'CC BY' is not a license ID",
        ),
    ],
)
def test_every_row_of_both_indexes_is_checked(
    side: str, row: object, error: type[ProvsnapError], message: str
) -> None:
    """Rows as data_root and license_root check them, after the other side ends."""
    rows = untyped([*OLD, row])
    old, new = (rows, OLD[:1]) if side == "old" else (OLD[:1], rows)
    with raises_exactly(error, message):
        diff_indexes(old, new)


@pytest.mark.parametrize("side", ["old", "new"])
def test_an_index_out_of_order_is_rejected(side: str) -> None:
    """A row whose _id sorts before the one above it, wherever it is."""
    rows = [("a:1", D1, "MIT"), ("a:3", D1, "MIT"), ("a:2", D1, "MIT")]
    old, new = (rows, rows[:2]) if side == "old" else (rows[:2], rows)
    message = f"the {side} index is not sorted by _id: a:2 follows a:3"
    with raises_exactly(UnsortedIndexError, message):
        diff_indexes(old, new)


@pytest.mark.parametrize("side", ["old", "new"])
def test_an_index_with_a_repeated_id_is_rejected(side: str) -> None:
    """The second row with one _id, even with other values."""
    rows = [("a:1", D1, "MIT"), ("a:2", D1, "MIT"), ("a:2", D2, "CC0-1.0")]
    old, new = (rows, [("a:0", D1, "MIT")]) if side == "old" else ([], rows)
    message = f"two rows of the {side} index have the _id a:2"
    with raises_exactly(DuplicateRecordIdError, message):
        diff_indexes(old, new)


def test_order_is_checked_from_the_second_row() -> None:
    """The first row has nothing above it, and a lone row is in order."""
    assert diff_indexes([("a:9", D1, "MIT")], []).removed == ("a:9",)
    assert diff_indexes([("0:0", D1, "MIT"), ("0:1", D1, "MIT")], []).removed == (
        "0:0",
        "0:1",
    )


CORE = str(Path(diffing.__file__).resolve().parent)


def _lines_run(function: Callable[[], object]) -> int:
    # The lines are counted through `sys.monitoring` with a free tool ID, so that
    # the count works beside any coverage tool.
    monitoring = sys.monitoring
    tool = next(tool for tool in range(6) if monitoring.get_tool(tool) is None)
    monitoring.use_tool_id(tool, "provsnap-test-work")
    lines = 0

    def count(code: CodeType, _line: int) -> None:
        nonlocal lines
        if code.co_filename.startswith(CORE):
            lines += 1

    try:
        monitoring.register_callback(tool, monitoring.events.LINE, count)
        monitoring.set_events(tool, monitoring.events.LINE)
        function()
    finally:
        monitoring.set_events(tool, monitoring.events.NO_EVENTS)
        monitoring.register_callback(tool, monitoring.events.LINE, None)
        monitoring.free_tool_id(tool)
    return lines


def _units(count: int) -> tuple[list[IndexRow], list[IndexRow]]:
    # Each unit of five `_id` values takes every path of the merge once: removed,
    # added, shared and equal, changed, and relicensed with the same hash.
    old: list[IndexRow] = []
    new: list[IndexRow] = []
    for unit in range(count):
        ids = [f"a:{5 * unit + offset:08d}" for offset in range(5)]
        old.append((ids[0], D1, "MIT"))
        new.append((ids[1], D1, "MIT"))
        for rows in (old, new):
            rows.append((ids[2], D1, "MIT"))
        old.extend([(ids[3], D1, "MIT"), (ids[4], D1, "MIT")])
        new.extend([(ids[3], D2, "MIT"), (ids[4], D1, "CC0-1.0")])
    return old, new


def test_the_work_grows_linearly_with_the_rows() -> None:
    """Each unit of rows adds the same number of lines run, at any size.

    The count is exact, not a timing, so the test is deterministic: the
    increments from 50 to 200 units are equal, and the count for 1,000
    units, 4,000 rows on each side, is the one that they predict.
    """
    work = {}
    for count in (50, 100, 150, 200, 1000):
        old, new = _units(count)
        work[count] = _lines_run(lambda old=old, new=new: diff_indexes(old, new))
    step = work[100] - work[50]
    assert step > 0
    assert work[150] - work[100] == step
    assert work[200] - work[150] == step
    assert work[1000] == work[50] + 19 * step


def test_a_large_diff_counts_every_row() -> None:
    """Twelve thousand rows on each side, every path many times."""
    old, new = _units(3000)
    diff = diff_indexes(old, new)
    assert (len(diff.added), len(diff.removed)) == (3000, 3000)
    assert (len(diff.shared), len(diff.changed)) == (9000, 3000)
    assert (len(diff.relicensed), len(diff.license_only)) == (3000, 3000)
    assert (diff.old_records, diff.new_records) == (12000, 12000)


def _index_summary(rows: list[tuple[str, str, str]]) -> IndexSummary:
    # What the data root and the license root give for the rows.
    summary = _summary_of(rows)
    return IndexSummary(
        records=summary.records,
        root_sha256=summary.root_sha256,
        license_root_sha256=summary.license_root_sha256,
    )


@pytest.mark.parametrize("member", ["root_sha256", "license_root_sha256"])
@pytest.mark.parametrize("value", [None, A.upper(), 7])
def test_an_index_summary_holds_two_roots(member: str, value: object) -> None:
    """Each root is a digest string."""
    members: dict[str, Any] = {
        "records": 0,
        "root_sha256": R1,
        "license_root_sha256": L1,
    }
    members[member] = value
    message = f"{member} must be a digest string, not {value!r}"
    with raises_exactly(InternalError, message):
        IndexSummary(**members)


@pytest.mark.parametrize("records", [-1, MAX_INTEGER + 1, True, "1"])
def test_an_index_summary_holds_a_count_of_a_lock(records: object) -> None:
    """From 0 to 2^53 - 1, and a bool is not an integer."""
    message = f"records must be an integer from 0 to 2^53 - 1, not {records!r}"
    with raises_exactly(InternalError, message):
        IndexSummary(records=untyped(records), root_sha256=R1, license_root_sha256=L1)


@pytest.mark.parametrize("rows", [[], OLD[:1], OLD, NEW], ids=["0", "1", "5", "6"])
def test_reading_an_index_gives_its_count_and_roots(
    rows: list[tuple[str, str, str]],
) -> None:
    """The count and the two roots, from rows read once, in batches or not."""
    assert read_index(rows) == _index_summary(rows)
    assert read_index(iter(rows)) == _index_summary(rows)


def test_a_stored_index_out_of_order_is_rejected() -> None:
    """`a:10` sorts before `a:2`, so numeric order is not byte order."""
    rows = [("a:2", D1, "MIT"), ("a:10", D1, "MIT")]
    message = "the stored index is not sorted by _id: a:10 follows a:2"
    with raises_exactly(UnsortedIndexError, message):
        read_index(rows)


def test_a_stored_index_with_a_repeated_id_is_rejected() -> None:
    """The second of two rows with one _id."""
    rows = [("a:1", D1, "MIT"), ("a:1", D1, "MIT"), ("a:2", D1, "MIT")]
    message = "two rows of the stored index have the _id a:1"
    with raises_exactly(DuplicateRecordIdError, message):
        read_index(rows)


def test_every_row_of_a_stored_index_is_checked() -> None:
    """A row is checked as data_root and license_root check it."""
    with raises_exactly(InternalError, "expected an index row as a triple, not list"):
        read_index(untyped([["a:1", D1, "MIT"]]))
    with raises_exactly(
        InvalidRecordValueError, "a:1: _license None is not a license ID"
    ):
        read_index(untyped([("a:1", D1, None)]))


@pytest.mark.parametrize("kind", [IndexSummary, RecordSetSummary])
def test_an_index_that_agrees_with_its_lock_passes(kind: type) -> None:
    """The lock's entry may be an index summary or a record-set summary."""
    lock = _index_summary(NEW)
    if kind is RecordSetSummary:
        lock = _summary_of(NEW, S2)
    assert check_index(iter(NEW), lock) == _index_summary(NEW)


@pytest.mark.parametrize(
    ("changes", "member"),
    [
        ({"records": 5}, "records"),
        ({"root_sha256": R1}, "root_sha256"),
        ({"license_root_sha256": L1}, "license_root_sha256"),
        ({"records": 5, "root_sha256": R1, "license_root_sha256": L1}, "records"),
        ({"root_sha256": R1, "license_root_sha256": L1}, "root_sha256"),
    ],
)
def test_an_index_that_disagrees_with_its_lock_is_rejected(
    changes: dict[str, Any], member: str
) -> None:
    """The count first, then the data root, then the license root."""
    found = _index_summary(NEW)
    lock = dataclasses.replace(found, **changes)
    message = (
        f"{member}: the index gives {getattr(found, member)}, and the lock"
        f" {getattr(lock, member)}"
    )
    with raises_exactly(IndexLockMismatchError, message):
        check_index(NEW, lock)


def test_an_index_is_checked_against_a_summary() -> None:
    """A mapping of the lock's members is not a summary."""
    lock = {"records": 0, "root_sha256": R1, "license_root_sha256": L1}
    message = "expected an IndexSummary or a RecordSetSummary, not dict"
    with raises_exactly(InternalError, message):
        check_index([], untyped(lock))


def test_a_record_set_without_indexes_is_compared_by_its_digests() -> None:
    """Bare locks give the change and the two record counts only."""
    old, new = _summary(S1, R1, L1, 2), _summary(S1, R2, L1, 5)
    assert diff_record_sets("rcsb.entries", old, new) == _entry(
        "rcsb.entries", RecordSetChange.DATA, old, new
    )


def test_a_record_set_with_indexes_is_compared_by_record() -> None:
    """The record-level difference is attached to the comparison."""
    old, new = _summary_of(OLD), _summary_of(NEW, S2)
    diff = diff_record_sets("demo.items", old, new, (OLD, NEW))
    assert diff == _entry(
        "demo.items", RecordSetChange.SCHEMA, old, new, diff_indexes(OLD, NEW)
    )


ENTRIES = [
    (
        "pdb:pdb_00001abc",
        "e0681715baddd0de214b2762ce08788c14a9363ed6bf4252d7d3fad17997dfe2",
    ),
    (
        "pdb:pdb_00002def",
        "59cadfa3ccdc1c522cbe47267173245467276e7426367f6802dff0d6b86c3690",
    ),
]


def test_a_license_change_of_the_specification_is_license_only() -> None:
    """`root-license-entries` against `...-one-license-changed`."""
    schema = VECTORS["schema-entries"]["sha256"]
    root = VECTORS["root-data-entries"]["sha256"]
    old_rows: list[IndexRow] = [
        (record_id, f"sha256:{sha}", "CC0-1.0") for record_id, sha in ENTRIES
    ]
    new_rows: list[IndexRow] = [
        (record_id, f"sha256:{sha}", row["_license"])
        for (record_id, sha), row in zip(
            ENTRIES,
            VECTORS["root-license-entries-one-license-changed"]["input"]["index_rows"],
            strict=True,
        )
    ]
    assert data_root([row[:2] for row in old_rows]) == root
    old = _summary(schema, root, VECTORS["root-license-entries"]["sha256"], 2)
    new = _summary(
        schema, root, VECTORS["root-license-entries-one-license-changed"]["sha256"], 2
    )
    diff = diff_record_sets("rcsb.entries", old, new, (old_rows, new_rows))
    assert diff.change is RecordSetChange.LICENSE_ONLY
    assert diff.records == _records(
        shared=("pdb:pdb_00001abc", "pdb:pdb_00002def"),
        relicensed=("pdb:pdb_00001abc",),
        license_only=("pdb:pdb_00001abc",),
    )


@pytest.mark.parametrize("name", ["entries", "rcsb.Entries", 7])
def test_a_record_set_diff_needs_a_record_set_name(name: object) -> None:
    """The record-set name grammar of "Record Sets" in the lock specification."""
    with raises_exactly(InternalError, f"{name!r} is not a record-set name"):
        diff_record_sets(untyped(name), _summary(), _summary())


@pytest.mark.parametrize("position", [0, 1])
def test_record_sets_are_compared_as_summaries(position: int) -> None:
    """A bare root is not a summary, on either side."""
    summaries: list[object] = [_summary(), _summary()]
    summaries[position] = R1
    with raises_exactly(InternalError, "expected a RecordSetSummary, not str"):
        compare_record_sets(*untyped(summaries))


@pytest.mark.parametrize(
    ("indexes", "kind"),
    [([OLD, NEW], "list"), ((OLD,), "tuple"), ((OLD, NEW, NEW), "tuple")],
)
def test_the_indexes_of_a_record_set_are_a_pair(indexes: object, kind: str) -> None:
    """An old and a new index, in a tuple of two."""
    message = f"expected an old and a new index as a pair, not {kind}"
    with raises_exactly(InternalError, message):
        diff_record_sets("demo.items", _summary(), _summary(), untyped(indexes))


@pytest.mark.parametrize(
    ("side", "old_count", "new_count"), [("old", 4, 6), ("new", 5, 7)]
)
def test_an_index_has_as_many_rows_as_its_lock_has_records(
    side: str, old_count: int, new_count: int
) -> None:
    """A stale or foreign index is an integrity failure."""
    old = dataclasses.replace(_summary_of(OLD), records=old_count)
    new = dataclasses.replace(_summary_of(NEW), records=new_count)
    rows, records = (5, old_count) if side == "old" else (6, new_count)
    message = (
        f"the {side} index of demo.items has {rows} rows, and its lock has"
        f" {records} records"
    )
    with raises_exactly(IndexLockMismatchError, message):
        diff_record_sets("demo.items", old, new, (OLD, NEW))


SAME = [("a:1", D1, "MIT"), ("a:2", D1, "MIT")]
ADDED = [("a:1", D1, "MIT"), ("a:3", D1, "MIT")]
CHANGED = [("a:1", D1, "MIT"), ("a:2", D2, "MIT")]
RELICENSED = [("a:1", D1, "MIT"), ("a:2", D1, "CC0-1.0")]
BOTH = [("a:1", D2, "MIT"), ("a:2", D1, "CC0-1.0")]


@pytest.mark.parametrize(
    ("roots", "new_rows", "disagrees"),
    [
        ((R1, L1, R1, L1), SAME, None),
        ((R1, L1, R1, L2), SAME, "license"),
        ((R1, L1, R2, L1), SAME, "data"),
        ((R1, L1, R2, L2), SAME, "data"),
        ((R1, L1, R1, L1), ADDED, "data"),
        ((R1, L1, R1, L2), ADDED, "data"),
        ((R1, L1, R2, L1), ADDED, "license"),
        ((R1, L1, R2, L2), ADDED, None),
        ((R1, L1, R1, L1), CHANGED, "data"),
        ((R1, L1, R2, L1), CHANGED, None),
        ((R1, L1, R2, L2), CHANGED, "license"),
        ((R1, L1, R1, L1), RELICENSED, "license"),
        ((R1, L1, R1, L2), RELICENSED, None),
        ((R1, L1, R2, L2), RELICENSED, "data"),
        ((R1, L1, R2, L1), BOTH, "license"),
        ((R1, L1, R2, L2), BOTH, None),
    ],
)
def test_the_indexes_agree_with_the_roots(
    roots: tuple[str, str, str, str], new_rows: list[IndexRow], disagrees: str | None
) -> None:
    """The two indexes and the two summaries must tell one story.

    A record is added, removed, or changed exactly when the data roots differ,
    and added, removed, or relicensed exactly when the license roots differ,
    whatever the data roots say.
    """
    old = _summary(S1, roots[0], roots[1], 2)
    new = _summary(S1, roots[2], roots[3], 2)
    if disagrees is None:
        diff = diff_record_sets("demo.items", old, new, (SAME, new_rows))
        assert diff.records == diff_indexes(SAME, new_rows)
        return
    message = f"the indexes of demo.items disagree with its {disagrees} roots"
    with raises_exactly(IndexLockMismatchError, message):
        diff_record_sets("demo.items", old, new, (SAME, new_rows))


def test_equal_license_roots_rule_out_a_relicensed_record() -> None:
    """A record whose hash and license both changed changes the license root.

    The new lock's license root is the old one, so the new index, with a
    license changed, cannot be the new lock's.
    """
    old_rows = [("a:1", D1, "MIT"), ("a:2", D1, "MIT")]
    new_rows = [("a:1", D2, "MIT"), ("a:2", D1, "CC0-1.0")]
    old = _summary_of(old_rows)
    new = dataclasses.replace(
        _summary_of(new_rows), license_root_sha256=old.license_root_sha256
    )
    message = "the indexes of demo.items disagree with its license roots"
    with raises_exactly(IndexLockMismatchError, message):
        diff_record_sets("demo.items", old, new, (old_rows, new_rows))
    diff = diff_record_sets(
        "demo.items", old, _summary_of(new_rows), (old_rows, new_rows)
    )
    assert diff.records == _records(
        shared=("a:1", "a:2"),
        changed=("a:1",),
        relicensed=("a:2",),
        license_only=("a:2",),
    )


def test_the_snapshot_diff_names_one_sided_record_sets() -> None:
    """Added and removed names are sorted, and so are the shared ones."""
    old = _snapshot(
        {
            "rcsb.files": _summary(),
            "pubchem.compounds": _summary(),
            "chembl.b": _summary(),
            "rcsb.entries": _summary(S2),
        },
        A,
    )
    new = _snapshot(
        {
            "rcsb.entries": _summary(),
            "chembl.c": _summary(),
            "chembl.a": _summary(),
            "pubchem.compounds": _summary(),
        },
        C,
        C,
    )
    diff = diff_snapshots(old, new)
    assert diff == SnapshotDiff(
        change=SnapshotChange.CONTENT,
        old_snapshot_id=A,
        new_snapshot_id=C,
        old_licensing_id=B,
        new_licensing_id=C,
        added=("chembl.a", "chembl.c"),
        removed=("chembl.b", "rcsb.files"),
        record_sets=(
            _entry("pubchem.compounds", RecordSetChange.EQUAL, _summary(), _summary()),
            _entry("rcsb.entries", RecordSetChange.SCHEMA, _summary(S2), _summary()),
        ),
    )


def test_the_snapshot_diff_lists_records_where_it_has_indexes() -> None:
    """A record set with both indexes is compared by record, the rest by digest."""
    items, files = _summary_of(OLD), _summary_of(NEW)
    old = _snapshot({"demo.items": items, "demo.files": items})
    new = _snapshot({"demo.items": files, "demo.files": files}, C, C)
    diff = diff_snapshots(old, new, {"demo.items": (iter(OLD), iter(NEW))})
    assert [(entry.name, entry.records) for entry in diff.record_sets] == [
        ("demo.files", None),
        ("demo.items", diff_indexes(OLD, NEW)),
    ]
    assert all(entry.change is RecordSetChange.DATA for entry in diff.record_sets)


def test_no_indexes_is_an_empty_mapping() -> None:
    """`None` and `{}` give the same difference."""
    old = _snapshot({"demo.items": _summary_of(OLD)})
    new = _snapshot({"demo.items": _summary_of(NEW)}, C, C)
    assert diff_snapshots(old, new) == diff_snapshots(old, new, {})


@pytest.mark.parametrize("name", ["demo.old", "demo.new", "demo.none", 7])
def test_indexes_are_given_only_for_record_sets_of_both_snapshots(
    name: object,
) -> None:
    """A record set of one snapshot has no records to compare."""
    old = _snapshot({"demo.both": _summary(), "demo.old": _summary()})
    new = _snapshot({"demo.both": _summary(), "demo.new": _summary()}, C, C)
    message = f"there are indexes for {name!r}, which is not in both snapshots"
    with raises_exactly(InternalError, message):
        diff_snapshots(old, new, untyped({"demo.both": ([], []), name: ([], [])}))


def test_the_indexes_of_a_snapshot_are_a_mapping() -> None:
    """A list of pairs does not name its record sets."""
    with raises_exactly(InternalError, "expected a mapping of index pairs, not list"):
        diff_snapshots(_snapshot({}), _snapshot({}), untyped([([], [])]))


@pytest.mark.parametrize("position", [0, 1])
def test_snapshots_are_compared_as_summaries(position: int) -> None:
    """A mapping of record sets alone has no IDs, on either side."""
    summaries: list[object] = [_snapshot({}), _snapshot({})]
    summaries[position] = {}
    with raises_exactly(InternalError, "expected a SnapshotSummary, not dict"):
        diff_snapshots(*untyped(summaries))


def _lock_summary(lock: dict[str, Any]) -> SnapshotSummary:
    # What a reader of the lock passes to the diff.
    licensing = {entry["name"]: entry for entry in lock["licensing"]["record_sets"]}
    return SnapshotSummary(
        snapshot_id=snapshot_id(lock["content"]),
        licensing_id=licensing_id(lock["licensing"]),
        record_sets={
            entry["name"]: RecordSetSummary(
                schema_sha256=entry["schema_sha256"],
                root_sha256=entry["root_sha256"],
                license_root_sha256=licensing[entry["name"]]["license_root_sha256"],
                records=entry["records"],
            )
            for entry in lock["content"]["record_sets"]
        },
    )


LOCK = VECTORS["lock-snapshot-id"]["input"]["lock"]


def test_a_registry_change_is_a_license_only_change() -> None:
    """`lock-licensing-changed`: the same snapshot ID, another licensing ID."""
    relicensed = copy.deepcopy(LOCK)
    relicensed["licensing"] = VECTORS["lock-licensing-changed"]["input"]["licensing"]
    old, new = _lock_summary(LOCK), _lock_summary(relicensed)
    assert new.licensing_id == VECTORS["lock-licensing-changed"]["sha256"]
    diff = diff_snapshots(old, new)
    assert diff.change is SnapshotChange.LICENSE_ONLY
    assert (diff.old_snapshot_id, diff.new_snapshot_id) == (
        old.snapshot_id,
        old.snapshot_id,
    )
    assert diff.new_licensing_id != diff.old_licensing_id
    assert (diff.added, diff.removed) == ((), ())
    assert [entry.change for entry in diff.record_sets] == [RecordSetChange.EQUAL] * 4


def test_a_changed_data_root_is_a_content_change() -> None:
    """`lock-leaf-changed-root`: one record set's data changed."""
    changed = copy.deepcopy(LOCK)
    (change,) = VECTORS["lock-leaf-changed-root"]["input"]["changes"]
    changed["content"]["record_sets"][2]["root_sha256"] = change["new_value"]
    old, new = _lock_summary(LOCK), _lock_summary(changed)
    assert new.snapshot_id == VECTORS["lock-leaf-changed-root"]["sha256"]
    diff = diff_snapshots(old, new)
    assert diff.change is SnapshotChange.CONTENT
    assert {entry.name: entry.change for entry in diff.record_sets} == {
        "chembl.egfr_activities": RecordSetChange.EQUAL,
        "pubchem.compounds": RecordSetChange.EQUAL,
        "rcsb.entries": RecordSetChange.DATA,
        "rcsb.files": RecordSetChange.EQUAL,
    }


def test_equal_inputs_give_equal_results() -> None:
    """Two runs over the same inputs give equal and equally hashed results."""

    def run() -> SnapshotDiff:
        old = _snapshot({"demo.items": _summary_of(OLD), "demo.x": _summary()})
        new = _snapshot({"demo.items": _summary_of(NEW), "demo.y": _summary()}, C, C)
        indexes: dict[str, tuple[Iterable[IndexRow], Iterable[IndexRow]]] = {
            "demo.items": (list(OLD), list(NEW))
        }
        return diff_snapshots(old, new, indexes)

    first, second = run(), run()
    assert first == second
    assert hash(first) == hash(second)
    assert repr(first) == repr(second)
    assert pickle.loads(pickle.dumps(first)) == first  # noqa: S301 - bytes this test wrote


ONE_SET = {"demo.a": _summary(S1, R1, L1, 2), "demo.b": _summary(S1, R1, L1, 3)}


@pytest.mark.parametrize(
    ("ids", "changes", "error"),
    [
        # IDs of the new snapshot, changes to its record sets, and the error.
        ((A, B), {}, None),
        ((A, C), {"demo.b": _summary(S1, R1, L2, 3)}, None),
        ((C, B), {"demo.b": _summary(S2, R2, L1, 4)}, None),
        ((A, C), {"demo.b": _summary(S2, R1, L1, 3)}, ("snapshot_id", "demo.b")),
        ((A, C), {"demo.b": _summary(S1, R2, L1, 3)}, ("snapshot_id", "demo.b")),
        ((A, C), {"demo.a": _summary(S1, R1, L1, 3)}, ("snapshot_id", "demo.a")),
        (
            (A, C),
            {"demo.a": _summary(S2, R1, L1, 2), "demo.b": _summary(S2, R1, L1, 3)},
            ("snapshot_id", "demo.a"),
        ),
        ((A, C), {"demo.c": _summary()}, ("snapshot_id", None)),
        ((A, C), {"demo.b": None}, ("snapshot_id", None)),
        ((C, B), {"demo.a": _summary(S1, R1, L2, 2)}, ("licensing_id", "demo.a")),
        ((C, B), {"demo.c": _summary()}, ("licensing_id", None)),
        ((C, B), {"demo.a": None}, ("licensing_id", None)),
        ((A, B), {"demo.b": _summary(S1, R1, L2, 3)}, ("licensing_id", "demo.b")),
    ],
)
def test_one_id_means_the_same_record_sets(
    ids: tuple[str, str],
    changes: dict[str, RecordSetSummary | None],
    error: tuple[str, str | None] | None,
) -> None:
    """Equal IDs mean equal record sets, as far as each ID covers them.

    One snapshot ID fixes the names, schemas, data roots, and counts, and one
    licensing ID the names and license roots. A pair that breaks this has an
    ID that is not the digest of what it comes with.
    """
    record_sets = {**ONE_SET, **changes}
    new_sets = {name: entry for name, entry in record_sets.items() if entry is not None}
    old, new = _snapshot(ONE_SET), _snapshot(new_sets, *ids)
    if error is None:
        assert diff_snapshots(old, new) == _mirrored(diff_snapshots(new, old))
        return
    id_name, name = error
    message = (
        f"the snapshots have one {id_name} and different record sets"
        if name is None
        else f"the snapshots have one {id_name}, and {name} differs in them"
    )
    condition = {
        "snapshot_id": SnapshotIdMismatchError,
        "licensing_id": LicensingIdMismatchError,
    }[id_name]
    for first, second in ((old, new), (new, old)):
        with raises_exactly(condition, message):
            diff_snapshots(first, second)


def _mirrored(diff: SnapshotDiff) -> SnapshotDiff:
    return SnapshotDiff(
        change=diff.change,
        old_snapshot_id=diff.new_snapshot_id,
        new_snapshot_id=diff.old_snapshot_id,
        old_licensing_id=diff.new_licensing_id,
        new_licensing_id=diff.old_licensing_id,
        added=diff.removed,
        removed=diff.added,
        record_sets=tuple(
            _entry(entry.name, entry.change, entry.new, entry.old)
            for entry in diff.record_sets
        ),
    )


def test_count_index_diff_matches_diff_indexes_across_all_cases() -> None:
    """Streaming `count_index_diff` matches `diff_indexes` counts on every branch."""
    cases: list[tuple[Iterable[IndexRow], Iterable[IndexRow]]] = [
        ([], []),
        (OLD, []),
        ([], NEW),
        (OLD, OLD),
        (OLD, NEW),
        (NEW, OLD),
        (
            [("a:2", D1, "MIT")],
            [("a:1", D1, "MIT")],
        ),
        (
            [("a:1", D1, "MIT")],
            [("a:2", D1, "MIT")],
        ),
        (
            [("a:1", D1, "MIT"), ("a:2", D1, "MIT"), ("a:3", D1, "MIT")],
            [("a:1", D2, "CC0-1.0"), ("a:2", D1, "CC0-1.0"), ("a:4", D1, "MIT")],
        ),
        _units(50),
    ]
    for old_rows, new_rows in cases:
        full = diff_indexes(old_rows, new_rows)
        counts = count_index_diff(iter(old_rows), iter(new_rows))
        assert counts == IndexDiffCounts(
            added=len(full.added),
            removed=len(full.removed),
            shared=len(full.shared),
            changed=len(full.changed),
            relicensed=len(full.relicensed),
            license_only=len(full.license_only),
        )
        assert counts.old_records == full.old_records
        assert counts.new_records == full.new_records


def test_count_index_diff_rejects_same_iterator_and_invalid_order() -> None:
    """`count_index_diff` enforces the exact same input checks as `diff_indexes`."""
    shared_iter = iter(OLD)
    with raises_exactly(
        InternalError,
        "the old and the new index are one iterator, which each would consume",
    ):
        count_index_diff(shared_iter, shared_iter)
    unsorted = [("a:2", D1, "MIT"), ("a:1", D1, "MIT")]
    with raises_exactly(
        UnsortedIndexError, "the old index is not sorted by _id: a:1 follows a:2"
    ):
        count_index_diff(unsorted, [])
    with raises_exactly(
        UnsortedIndexError, "the new index is not sorted by _id: a:1 follows a:2"
    ):
        count_index_diff([], unsorted)
    duplicate = [("a:1", D1, "MIT"), ("a:1", D2, "MIT")]
    with raises_exactly(
        DuplicateRecordIdError, "two rows of the old index have the _id a:1"
    ):
        count_index_diff(duplicate, [])
    with raises_exactly(
        DuplicateRecordIdError, "two rows of the new index have the _id a:1"
    ):
        count_index_diff([], duplicate)
