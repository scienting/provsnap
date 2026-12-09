# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Two snapshots compared record set by record set, and record by record.

Builds on "Index, Roots, and the Record-Set Digest" in the lock specification
(`docs/spec/lock-v1.md`). What a lock says about each record set is in
"Record Sets" and "`licensing`" in the lock specification, and what changes
each ID is in "Sensitivity" in the lock specification. The categories and the
checks are those of "Diff of Two Snapshots (Informative)" in the lock
specification. The reasons are in ADR 0023, for the index and its roots,
ADR 0026, for what a diff of bare locks or of indexes can report, and ADR 0017,
for two locks with one ID and different contents. It reads indexes, and
compares at three levels:

- **Index** (`read_index` and `check_index`). A stored index is read in one
  pass, in strictly ascending `_id` byte order, and checked against what
  its lock says of its record set: the record count and both roots.
- **Record set** (`compare_record_sets`). Two summaries of one record set, as
  a lock's `content` and `licensing` give them, are compared by their
  schema hash, data root, and license root, which together make the
  record-set digest. This is all that two bare locks allow.
- **Record** (`diff_indexes`). Two indexes of one record set, each sorted by
  `_id`, are merged in one pass. The result lists the `_id` values that were
  added, removed, and shared, and among the shared ones those whose record
  hash changed and those whose license alone changed.
- **Snapshot** (`diff_snapshots`). Two snapshots are compared by their IDs,
  by the names of their record sets, and record set by record set. A
  license-only change is the same `snapshot_id` with another
  `licensing_id`.

Records are matched by record-set name and `_id`: a record of one record set
is never compared with a record of another. Every result is a frozen value
built only from its inputs, and every list of names or IDs in it is sorted in
byte order, so equal inputs always give equal results.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import override

from provsnap._core.canonical import (
    MAX_INTEGER,
    canonical_json,
    is_digest_string,
    misuse,
)
from provsnap._core.errors import (
    DuplicateRecordIdError,
    IndexLockMismatchError,
    InternalError,
    LicensingIdMismatchError,
    SnapshotIdMismatchError,
    UnsortedIndexError,
)
from provsnap._core.merkle import (
    MerkleAccumulator,
    check_record_license,
    check_record_sha256,
    record_set_digest,
)
from provsnap._core.records import check_record_id
from provsnap._core.schema import RECORD_SET_NAME

type IndexRow = tuple[object, object, object]
"""One row of an index as a diff reads it: `(_id, _record_sha256, _license)`.

These are three of the five columns of an index. The other two,
`_public_on` and `_public_precision`, are hashed columns, so a change to
either one changes `_record_sha256`.
"""

_ROW_SIZE = 3
_PAIR_SIZE = 2
_CONTENT_MEMBERS = ("schema_sha256", "root_sha256", "records")
_LICENSING_MEMBERS = ("license_root_sha256",)
_INDEX_MEMBERS = ("records", "root_sha256", "license_root_sha256")


class RecordSetChange(StrEnum):
    """How one record set differs between two snapshots.

    The members are listed in order of precedence: when more than one digest
    differs, the first member that applies names the change.
    """

    SCHEMA = "schema"
    """The schema hash differs."""

    DATA = "data"
    """The schema hash is equal and the data root differs."""

    LICENSE_ONLY = "license_only"
    """Only the license root differs: the same records under other licenses."""

    EQUAL = "equal"
    """The schema hash, the data root, and the license root are all equal, and
    so is the record-set digest."""


class SnapshotChange(StrEnum):
    """How two snapshots differ, by their two IDs."""

    EQUAL = "equal"
    """The same `snapshot_id` and the same `licensing_id`."""

    LICENSE_ONLY = "license_only"
    """The same `snapshot_id` and another `licensing_id`: the same data
    under another license assessment."""

    CONTENT = "content"
    """Another `snapshot_id`: something in `content` differs."""


@dataclass(frozen=True, slots=True, kw_only=True)
class IndexSummary:
    """What an index alone gives of its record set.

    Attributes:
        records: The number of rows, which is the number of leaves of both
            roots.
        root_sha256: The data root, as a digest string.
        license_root_sha256: The license root, as a digest string.

    Raises:
        InternalError: If a root is not a digest string, or `records` is not
            an integer from 0 to 2^53 - 1: the values come from a checked lock
            or from `read_index`.
    """

    records: int
    root_sha256: str
    license_root_sha256: str

    def __post_init__(self) -> None:
        """Check the values, which come from a checked lock or an index."""
        _check_digests(self, ("root_sha256", "license_root_sha256"))
        _check_record_count(self.records)


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetSummary:
    """What a lock says about one of its record sets.

    The schema hash, the data root, and the record count come from the
    record set's entry in `content.record_sets`, and the license root from
    its entry in `licensing.record_sets`.

    Attributes:
        schema_sha256: The schema hash, as a digest string.
        root_sha256: The data root, as a digest string.
        license_root_sha256: The license root, as a digest string.
        records: The number of records, which is the number of leaves of both
            roots.

    Raises:
        InternalError: If a digest is not a digest string, or `records` is
            not an integer from 0 to 2^53 - 1: the values come from a checked
            lock.
    """

    schema_sha256: str
    root_sha256: str
    license_root_sha256: str
    records: int

    def __post_init__(self) -> None:
        """Check the values, which come from a checked lock."""
        _check_digests(self, ("schema_sha256", "root_sha256", "license_root_sha256"))
        _check_record_count(self.records)

    @property
    def digest(self) -> str:
        """The record-set digest, under which the tables are stored."""
        return record_set_digest(
            self.root_sha256, self.schema_sha256, self.license_root_sha256
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotSummary:
    """What a diff needs of one lock: its two IDs and its record sets.

    Attributes:
        snapshot_id: The lock's `snapshot_id`, as a digest string.
        licensing_id: The lock's `licensing_id`, as a digest string.
        record_sets: Each record set of the lock, by its name. The summary
            keeps a read-only copy, in byte order of the names, so that equal
            summaries hash alike and a summary pickles.

    Raises:
        InternalError: If an ID is not a digest string, `record_sets` is not
            a mapping, a name is not a record-set name, or a value is not a
            `RecordSetSummary`: the values come from a checked lock.
    """

    snapshot_id: str
    licensing_id: str
    record_sets: Mapping[str, RecordSetSummary]

    def __post_init__(self) -> None:
        """Check the values, and keep a read-only copy of `record_sets`."""
        _check_digests(self, ("snapshot_id", "licensing_id"))
        if not isinstance(self.record_sets, Mapping):
            raise misuse(self.record_sets, "a mapping of record-set summaries")
        for name, summary in self.record_sets.items():
            if type(name) is not str or RECORD_SET_NAME.fullmatch(name) is None:
                msg = f"{name!r} is not a record-set name"
                raise InternalError(msg)
            if type(summary) is not RecordSetSummary:
                raise misuse(summary, "a RecordSetSummary")
        # The dataclass is frozen, so the copy is stored past its `__setattr__`.
        # Record-set names are ASCII, so `str` order is byte order.
        copied = dict(sorted(self.record_sets.items()))
        object.__setattr__(self, "record_sets", MappingProxyType(copied))

    @override
    def __hash__(self) -> int:
        """Hash the IDs and the record sets, which are stored in name order."""
        return hash((self.snapshot_id, self.licensing_id, *self.record_sets.items()))

    @override
    def __reduce__(self) -> tuple[object, tuple[str, str, dict[str, object]]]:
        """Pickle through the constructor, which checks the values again."""
        return _snapshot_summary, (
            self.snapshot_id,
            self.licensing_id,
            dict(self.record_sets),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordDiff:
    """The record-level difference of two indexes of one record set.

    Each tuple holds `_id` values in byte order. `changed`,
    `relicensed`, and `license_only` are subsets of `shared`:
    `license_only` is the part of `relicensed` outside `changed`. A
    shared record whose record hash and license both changed is in
    `changed` and in `relicensed`.

    Attributes:
        added: In the new index only.
        removed: In the old index only.
        shared: In both indexes.
        changed: Shared, with another `_record_sha256`.
        relicensed: Shared, with another `_license`.
        license_only: Shared, with the same `_record_sha256` and another
            `_license`.
    """

    added: tuple[str, ...]
    removed: tuple[str, ...]
    shared: tuple[str, ...]
    changed: tuple[str, ...]
    relicensed: tuple[str, ...]
    license_only: tuple[str, ...]

    @property
    def old_records(self) -> int:
        """The number of rows of the old index."""
        return len(self.removed) + len(self.shared)

    @property
    def new_records(self) -> int:
        """The number of rows of the new index."""
        return len(self.added) + len(self.shared)


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetDiff:
    """The difference of one record set that two snapshots both have.

    Attributes:
        name: The record set's name.
        change: How the record set differs, by its digests.
        old: The record set in the old snapshot, with its record count.
        new: The record set in the new snapshot, with its record count.
        records: The record-level difference, or `None` when the diff was not
            given both indexes. Without it, only `change` and the two record
            counts describe the difference.
    """

    name: str
    change: RecordSetChange
    old: RecordSetSummary
    new: RecordSetSummary
    records: RecordDiff | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotDiff:
    """The difference of two snapshots.

    Attributes:
        change: How the snapshots differ, by their two IDs.
        old_snapshot_id: The old snapshot's `snapshot_id`.
        new_snapshot_id: The new snapshot's `snapshot_id`.
        old_licensing_id: The old snapshot's `licensing_id`.
        new_licensing_id: The new snapshot's `licensing_id`.
        added: The names of the record sets in the new snapshot only, sorted.
        removed: The names of the record sets in the old snapshot only, sorted.
        record_sets: One difference for each record set in both snapshots,
            sorted by name, equal ones included.
    """

    change: SnapshotChange
    old_snapshot_id: str
    new_snapshot_id: str
    old_licensing_id: str
    new_licensing_id: str
    added: tuple[str, ...]
    removed: tuple[str, ...]
    record_sets: tuple[RecordSetDiff, ...]


def read_index(index: Iterable[IndexRow]) -> IndexSummary:
    """Read a stored index in one pass, and compute what it gives of its record set.

    The rows must come in strictly ascending `_id` byte order, as a stored
    index is, and each row is checked as it is read.

    Args:
        index: The index, as `(_id, _record_sha256, _license)` rows, from
            any iterable, such as a generator over the batches of a table.

    Returns:
        The number of rows, the data root, and the license root.

    Raises:
        InternalError: If a row is not a triple.
        NullNotAllowedError: If an `_id` is null.
        TypeMismatchError: If an `_id` is not a string.
        InvalidRecordIdError: If an `_id` breaks its grammar.
        InvalidRecordValueError: If a `_record_sha256` is not a digest
            string or a `_license` is not a license ID, null included.
        UnsortedIndexError: If a row's `_id` sorts before the `_id` of the
            row before it.
        DuplicateRecordIdError: If a row's `_id` is that of the row before
            it.
    """
    data_tree = MerkleAccumulator()
    license_tree = MerkleAccumulator()
    for record_id, record_hash, license_id in _checked_rows(index, "stored"):
        data_tree.add(canonical_json([record_id, record_hash]))
        license_tree.add(canonical_json([record_id, license_id]))
    return IndexSummary(
        records=data_tree.count,
        root_sha256=data_tree.root_digest(),
        license_root_sha256=license_tree.root_digest(),
    )


def check_index(
    index: Iterable[IndexRow], lock: IndexSummary | RecordSetSummary
) -> IndexSummary:
    """Read a stored index in one pass, and check it against its lock.

    The index is its lock's only when its number of rows is the lock's
    `records`, its data root the lock's `root_sha256`, and its license
    root the lock's `license_root_sha256`, in that order of checking.

    Args:
        index: The index, as `read_index` takes it.
        lock: What the lock says of the record set.

    Returns:
        What the index gives, which is then what the lock says.

    Raises:
        InternalError: If `lock` is neither an `IndexSummary` nor a
            `RecordSetSummary`.
        IndexLockMismatchError: If the index disagrees with the lock.
        ProvsnapError: Each error that `read_index` raises.

    Examples:
        >>> from provsnap._core.canonical import digest
        >>> empty = digest(b"")
        >>> lock = IndexSummary(records=0, root_sha256=empty, license_root_sha256=empty)
        >>> check_index([], lock) == lock
        True
    """
    if type(lock) is not IndexSummary and type(lock) is not RecordSetSummary:
        raise misuse(lock, "an IndexSummary or a RecordSetSummary")
    found = read_index(index)
    for name in _INDEX_MEMBERS:
        given, expected = getattr(found, name), getattr(lock, name)
        if given != expected:
            msg = f"{name}: the index gives {given}, and the lock {expected}"
            raise IndexLockMismatchError(msg)
    return found


def compare_record_sets(
    old: RecordSetSummary, new: RecordSetSummary
) -> RecordSetChange:
    """Classify how one record set differs between two snapshots.

    Bare locks allow only this comparison: a lock holds roots, not `_id`
    values, so which records differ needs both indexes (`diff_indexes`).

    Args:
        old: The record set in the old snapshot.
        new: The record set in the new snapshot.

    Returns:
        `RecordSetChange.SCHEMA` if the schema hashes differ; otherwise
        `RecordSetChange.DATA` if the data roots differ; otherwise
        `RecordSetChange.LICENSE_ONLY` if the license roots differ; otherwise
        `RecordSetChange.EQUAL`, and then the record-set digests are equal.

    Raises:
        InternalError: If either argument is not a `RecordSetSummary`.
    """
    for summary in (old, new):
        if type(summary) is not RecordSetSummary:
            raise misuse(summary, "a RecordSetSummary")
    if old.schema_sha256 != new.schema_sha256:
        return RecordSetChange.SCHEMA
    if old.root_sha256 != new.root_sha256:
        return RecordSetChange.DATA
    if old.license_root_sha256 != new.license_root_sha256:
        return RecordSetChange.LICENSE_ONLY
    return RecordSetChange.EQUAL


@dataclass(frozen=True, slots=True, kw_only=True)
class IndexDiffCounts:
    """Streaming counts of how two sorted indexes differ, using O(1) memory.

    Attributes:
        added: Number of `_id` values present only in `new`.
        removed: Number of `_id` values present only in `old`.
        shared: Number of `_id` values present in both `old` and `new`.
        changed: Number of shared records whose `_record_sha256` differs.
        relicensed: Number of shared records whose `_license` differs.
        license_only: Number of shared records whose `_license` differs while
            `_record_sha256` is unchanged.
    """

    added: int
    removed: int
    shared: int
    changed: int
    relicensed: int
    license_only: int

    @property
    def old_records(self) -> int:
        """Total records in `old`."""
        return self.removed + self.shared

    @property
    def new_records(self) -> int:
        """Total records in `new`."""
        return self.added + self.shared


def count_index_diff(
    old: Iterable[IndexRow], new: Iterable[IndexRow]
) -> IndexDiffCounts:
    """Count how two sorted indexes differ in one streaming O(1)-memory pass.

    Validates every row of `old` and `new` with the exact same rules as
    `diff_indexes`, without materializing `_id` lists in memory.

    Args:
        old: The old index, as `(_id, _record_sha256, _license)` rows in
            strictly ascending `_id` order.
        new: The new index, in the same form.

    Returns:
        The counts of added, removed, shared, changed, relicensed, and
        license-only records.

    Raises:
        InternalError: If both arguments are one iterator, or a row is not a
            triple.
        NullNotAllowedError: If an `_id` is null.
        TypeMismatchError: If an `_id` is not a string.
        InvalidRecordIdError: If an `_id` breaks its grammar.
        InvalidRecordValueError: If a `_record_sha256` or `_license` is
            invalid.
        UnsortedIndexError: If rows are not strictly sorted by `_id`.
        DuplicateRecordIdError: If two rows share an `_id`.
    """
    old_iterator, new_iterator = iter(old), iter(new)
    if old_iterator is new_iterator:
        msg = "the old and the new index are one iterator, which each would consume"
        raise InternalError(msg)
    old_rows = _checked_rows(old_iterator, "old")
    new_rows = _checked_rows(new_iterator, "new")
    added = removed = shared = changed = relicensed = license_only = 0
    old_row = next(old_rows, None)
    new_row = next(new_rows, None)
    while old_row is not None and new_row is not None:
        old_id, new_id = old_row[0], new_row[0]
        if old_id < new_id:
            removed += 1
            old_row = next(old_rows, None)
        elif new_id < old_id:
            added += 1
            new_row = next(new_rows, None)
        else:
            shared += 1
            same_hash = old_row[1] == new_row[1]
            if not same_hash:
                changed += 1
            if old_row[2] != new_row[2]:
                relicensed += 1
                if same_hash:
                    license_only += 1
            old_row = next(old_rows, None)
            new_row = next(new_rows, None)
    while old_row is not None:
        removed += 1
        old_row = next(old_rows, None)
    while new_row is not None:
        added += 1
        new_row = next(new_rows, None)
    return IndexDiffCounts(
        added=added,
        removed=removed,
        shared=shared,
        changed=changed,
        relicensed=relicensed,
        license_only=license_only,
    )


def diff_indexes(old: Iterable[IndexRow], new: Iterable[IndexRow]) -> RecordDiff:
    """Compare two indexes of one record set, record by record.

    Both indexes are read once, row by row, and merged in a single pass, so
    the work grows linearly with the number of rows. Rows may come from any
    iterable, such as a generator over the batches of a table. Every row is
    checked, including those after the end of the other index.

    Args:
        old: The old index, as `(_id, _record_sha256, _license)` rows in
            strictly ascending `_id` order.
        new: The new index, in the same form.

    Returns:
        The added, removed, shared, changed, relicensed, and license-only
        `_id` values.

    Raises:
        InternalError: If both arguments are one iterator, or a row is not a
            triple.
        NullNotAllowedError: If an `_id` is null.
        TypeMismatchError: If an `_id` is not a string.
        InvalidRecordIdError: If an `_id` breaks its grammar.
        InvalidRecordValueError: If a `_record_sha256` is not a digest
            string or a `_license` is not a license ID, null included.
        UnsortedIndexError: If a row's `_id` sorts before the `_id` of the
            row before it.
        DuplicateRecordIdError: If a row's `_id` is that of the row before
            it.

    Examples:
        >>> one, two = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        >>> old = [("a:1", one, "CC0-1.0"), ("a:2", one, "CC0-1.0")]
        >>> new = [("a:2", one, "MIT"), ("a:3", two, "MIT")]
        >>> diff = diff_indexes(old, new)
        >>> diff.added, diff.removed, diff.shared, diff.license_only
        (('a:3',), ('a:1',), ('a:2',), ('a:2',))
    """
    old_iterator, new_iterator = iter(old), iter(new)
    if old_iterator is new_iterator:
        msg = "the old and the new index are one iterator, which each would consume"
        raise InternalError(msg)
    old_rows = _checked_rows(old_iterator, "old")
    new_rows = _checked_rows(new_iterator, "new")
    added: list[str] = []
    removed: list[str] = []
    shared: list[str] = []
    changed: list[str] = []
    relicensed: list[str] = []
    license_only: list[str] = []
    old_row = next(old_rows, None)
    new_row = next(new_rows, None)
    while old_row is not None and new_row is not None:
        old_id, new_id = old_row[0], new_row[0]
        if old_id < new_id:
            removed.append(old_id)
            old_row = next(old_rows, None)
        elif new_id < old_id:
            added.append(new_id)
            new_row = next(new_rows, None)
        else:
            shared.append(old_id)
            same_hash = old_row[1] == new_row[1]
            if not same_hash:
                changed.append(old_id)
            if old_row[2] != new_row[2]:
                relicensed.append(old_id)
                if same_hash:
                    license_only.append(old_id)
            old_row = next(old_rows, None)
            new_row = next(new_rows, None)
    while old_row is not None:
        removed.append(old_row[0])
        old_row = next(old_rows, None)
    while new_row is not None:
        added.append(new_row[0])
        new_row = next(new_rows, None)
    return RecordDiff(
        added=tuple(added),
        removed=tuple(removed),
        shared=tuple(shared),
        changed=tuple(changed),
        relicensed=tuple(relicensed),
        license_only=tuple(license_only),
    )


def diff_record_sets(
    name: str,
    old: RecordSetSummary,
    new: RecordSetSummary,
    indexes: tuple[Iterable[IndexRow], Iterable[IndexRow]] | None = None,
) -> RecordSetDiff:
    """Compare one record set of two snapshots, by record when both indexes exist.

    Each index must belong to its lock: a caller that read it from outside the
    lock checks it first against the lock's roots. The diff then checks that
    the two agree as far as it can see without hashing. Each index must have as
    many rows as its lock has records. A record must be added, removed, or
    changed exactly when the data roots differ, and added, removed, or
    relicensed exactly when the license roots differ.

    Args:
        name: The record set's name.
        old: The record set in the old snapshot.
        new: The record set in the new snapshot.
        indexes: The old and the new index, as `diff_indexes` takes them, or
            `None` to compare the summaries alone.

    Returns:
        The difference, with a record-level part when `indexes` is given.

    Raises:
        InternalError: If `name` is not a record-set name, a summary is not a
            `RecordSetSummary`, or `indexes` is neither `None` nor a pair.
        IndexLockMismatchError: If an index does not agree with its summary,
            as above.
        ProvsnapError: Each error that `diff_indexes` raises.
    """
    if type(name) is not str or RECORD_SET_NAME.fullmatch(name) is None:
        msg = f"{name!r} is not a record-set name"
        raise InternalError(msg)
    change = compare_record_sets(old, new)
    if indexes is None:
        return RecordSetDiff(name=name, change=change, old=old, new=new, records=None)
    if type(indexes) is not tuple or len(indexes) != _PAIR_SIZE:
        raise misuse(indexes, "an old and a new index as a pair")
    records = diff_indexes(*indexes)
    _check_agreement(name, old, new, records)
    return RecordSetDiff(name=name, change=change, old=old, new=new, records=records)


def diff_snapshots(
    old: SnapshotSummary,
    new: SnapshotSummary,
    indexes: Mapping[str, tuple[Iterable[IndexRow], Iterable[IndexRow]]] | None = None,
) -> SnapshotDiff:
    """Compare two snapshots by their IDs, their record sets, and their records.

    Each record set in both snapshots is compared by `diff_record_sets`, by
    record when `indexes` holds its pair of indexes and by its digests and
    record counts otherwise. A record set in one snapshot only is named, and
    its records are not listed.

    Args:
        old: The old snapshot.
        new: The new snapshot.
        indexes: The old and the new index, by record-set name, for some or
            all record sets that both snapshots have. `None` is the same as an
            empty mapping.

    Returns:
        The difference.

    Raises:
        InternalError: If a summary is not a `SnapshotSummary`, `indexes` is
            not a mapping, or it names a record set that is not in both
            snapshots.
        SnapshotIdMismatchError: If the snapshots have one `snapshot_id`
            and their record sets differ in name, schema hash, data root, or
            record count.
        LicensingIdMismatchError: If they have one `licensing_id` and their
            record sets differ in name or license root.
        ProvsnapError: Each error that `diff_record_sets` raises.
    """
    for summary in (old, new):
        if type(summary) is not SnapshotSummary:
            raise misuse(summary, "a SnapshotSummary")
    pairs = {} if indexes is None else indexes
    if not isinstance(pairs, Mapping):
        raise misuse(pairs, "a mapping of index pairs")
    old_sets, new_sets = old.record_sets, new.record_sets
    for name in pairs:
        if name not in old_sets or name not in new_sets:
            msg = f"there are indexes for {name!r}, which is not in both snapshots"
            raise InternalError(msg)
    _check_ids(old, new)
    # Record-set names are ASCII, so `str` order is byte order.
    common = sorted(old_sets.keys() & new_sets.keys())
    return SnapshotDiff(
        change=_snapshot_change(old, new),
        old_snapshot_id=old.snapshot_id,
        new_snapshot_id=new.snapshot_id,
        old_licensing_id=old.licensing_id,
        new_licensing_id=new.licensing_id,
        added=tuple(sorted(new_sets.keys() - old_sets.keys())),
        removed=tuple(sorted(old_sets.keys() - new_sets.keys())),
        record_sets=tuple(
            diff_record_sets(name, old_sets[name], new_sets[name], pairs.get(name))
            for name in common
        ),
    )


def _checked_rows(
    index: Iterable[IndexRow], side: str
) -> Iterator[tuple[str, str, str]]:
    # Check each row as data_root and license_root do, and check that the _id
    # values ascend strictly. An _id is ASCII, so `str` order is byte order,
    # and a repeated _id follows itself. Every _id sorts after the empty
    # string, so the first row needs no case of its own.
    previous = ""
    for row in index:
        if type(row) is not tuple or len(row) != _ROW_SIZE:
            raise misuse(row, "an index row as a triple")
        record_id = check_record_id(row[0])
        record_hash = check_record_sha256(record_id, row[1])
        license_id = check_record_license(record_id, row[2])
        if record_id <= previous:
            if record_id == previous:
                msg = f"two rows of the {side} index have the _id {record_id}"
                raise DuplicateRecordIdError(msg)
            msg = (
                f"the {side} index is not sorted by _id: {record_id} follows {previous}"
            )
            raise UnsortedIndexError(msg)
        previous = record_id
        yield record_id, record_hash, license_id


def _check_digests(summary: object, names: tuple[str, ...]) -> None:
    # The digests of a summary come from a checked lock or from an index, so
    # a value that is not a digest string is a defect in the caller.
    for name in names:
        value = getattr(summary, name)
        if not is_digest_string(value):
            msg = f"{name} must be a digest string, not {value!r}"
            raise InternalError(msg)


def _check_record_count(records: object) -> None:
    # A count of a lock: an integer from 0 to 2^53 - 1.
    if type(records) is not int or not 0 <= records <= MAX_INTEGER:
        msg = f"records must be an integer from 0 to 2^53 - 1, not {records!r}"
        raise InternalError(msg)


def _check_agreement(
    name: str, old: RecordSetSummary, new: RecordSetSummary, records: RecordDiff
) -> None:
    # What the two summaries imply about the record-level difference. A
    # disagreement shows that an index is not its lock's, which is reported as
    # such though no root is computed.
    for side, summary, rows in (
        ("old", old, records.old_records),
        ("new", new, records.new_records),
    ):
        if rows != summary.records:
            msg = (
                f"the {side} index of {name} has {rows} rows, and its lock has"
                f" {summary.records} records"
            )
            raise IndexLockMismatchError(msg)
    same_data = old.root_sha256 == new.root_sha256
    if same_data == bool(records.added or records.removed or records.changed):
        msg = f"the indexes of {name} disagree with its data roots"
        raise IndexLockMismatchError(msg)
    same_licenses = old.license_root_sha256 == new.license_root_sha256
    if same_licenses == bool(records.added or records.removed or records.relicensed):
        msg = f"the indexes of {name} disagree with its license roots"
        raise IndexLockMismatchError(msg)


def _check_ids(old: SnapshotSummary, new: SnapshotSummary) -> None:
    # One ID is one content or one licensing, and so the same record sets with
    # the same members of each. A pair that breaks this has an ID that is not
    # the digest of what it comes with. A summary keeps its record sets in name
    # order, so the first difference named is the first in byte order.
    for id_name, members, error in (
        ("snapshot_id", _CONTENT_MEMBERS, SnapshotIdMismatchError),
        ("licensing_id", _LICENSING_MEMBERS, LicensingIdMismatchError),
    ):
        if getattr(old, id_name) != getattr(new, id_name):
            continue
        if old.record_sets.keys() != new.record_sets.keys():
            msg = f"the snapshots have one {id_name} and different record sets"
            raise error(msg)
        for name, before in old.record_sets.items():
            after = new.record_sets[name]
            if any(getattr(before, m) != getattr(after, m) for m in members):
                msg = f"the snapshots have one {id_name}, and {name} differs in them"
                raise error(msg)


def _snapshot_summary(
    snapshot_id: str, licensing_id: str, record_sets: dict[str, RecordSetSummary]
) -> SnapshotSummary:
    # Pickle calls this with positional arguments, which the keyword-only
    # constructor does not take.
    return SnapshotSummary(
        snapshot_id=snapshot_id, licensing_id=licensing_id, record_sets=record_sets
    )


def _snapshot_change(old: SnapshotSummary, new: SnapshotSummary) -> SnapshotChange:
    # Licensing never enters snapshot_id.
    if old.snapshot_id != new.snapshot_id:
        return SnapshotChange.CONTENT
    if old.licensing_id != new.licensing_id:
        return SnapshotChange.LICENSE_ONLY
    return SnapshotChange.EQUAL
