# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `diff` run: compare two snapshot locks, optionally down to individual records.

Implements ADR 0026 and ADR 0100:

- Strictly reads both lockfiles through `read_lock` without touching the local
  store when `records=False`.
- Classifies `snapshot_id`, `licensing_id`, and every record set into added,
  removed, changed, and unchanged groups with per-record-set `records_a`,
  `records_b`, `root_changed`, `license_root_changed`, and `schema_changed`.
- When `records=True`, opens the store read-only (`open_read`), reads and
  verifies both record-set tables through `ParquetTableStore` (the single safe
  Parquet read mode, ADR 0086), and delegates to `provsnap._core.diffing` to
  produce sorted `added`, `removed`, `changed`, and `license_changed` `_id`
  tuples.
"""

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from anyio import to_thread

from provsnap._clock import SystemClock
from provsnap._core.diffing import (
    IndexRow,
    RecordSetChange,
    RecordSetSummary,
    SnapshotChange,
    SnapshotSummary,
    diff_snapshots,
)
from provsnap._core.errors import InternalError, UsageError, VerifyAbsentError
from provsnap._core.lock import Lock
from provsnap._core.reader import read_lock
from provsnap._engine.inputs import read_lock_file, user_input
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._ports import TableRecord
from provsnap._store.disk import Access
from provsnap._store.store import ReadStore, RunOptions, open_read
from provsnap._store.tables import ParquetTableStore

__all__ = [
    "DiffReport",
    "RecordSetDiffReport",
    "diff_run",
]

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetDiffReport:
    """Comparison of one record set present in both locks.

    Attributes:
        name: Full record-set name.
        change: Classification from `provsnap._core.diffing.RecordSetChange`.
        records_a: Record count in lock A.
        records_b: Record count in lock B.
        root_changed: Whether `root_sha256` differs.
        license_root_changed: Whether `license_root_sha256` differs.
        schema_changed: Whether `schema_sha256` differs.
        added: Record `_id` values present only in lock B (when `records=True`).
        removed: Record `_id` values present only in lock A (when `records=True`).
        changed: Shared record `_id` values with a different `_record_sha256`.
        license_changed: Shared record `_id` values with a different `_license`.
        records_compared: Whether record-level index comparison ran.
    """

    name: str
    change: RecordSetChange
    records_a: int
    records_b: int
    root_changed: bool
    license_root_changed: bool
    schema_changed: bool
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    license_changed: tuple[str, ...] = ()
    records_compared: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class DiffReport:
    """Result of comparing two snapshot locks.

    Attributes:
        change: Overall snapshot difference (`equal`, `license_only`, or `content`).
        snapshot_id_a: `snapshot_id` of lock A.
        snapshot_id_b: `snapshot_id` of lock B.
        licensing_id_a: `licensing_id` of lock A.
        licensing_id_b: `licensing_id` of lock B.
        added_record_sets: Record-set names present only in lock B, sorted.
        removed_record_sets: Record-set names present only in lock A, sorted.
        changed_record_sets: Record sets present in both locks that differ.
        unchanged_record_sets: Record sets present in both locks that are equal.
        notices: Notices emitted while reading the store, if any.
    """

    change: SnapshotChange
    snapshot_id_a: str
    snapshot_id_b: str
    licensing_id_a: str
    licensing_id_b: str
    added_record_sets: tuple[str, ...]
    removed_record_sets: tuple[str, ...]
    changed_record_sets: tuple[RecordSetDiffReport, ...]
    unchanged_record_sets: tuple[RecordSetDiffReport, ...]
    notices: tuple[str, ...] = ()

    @property
    def equal(self) -> bool:
        """Return whether both locks have the same content and licensing IDs."""
        return self.change is SnapshotChange.EQUAL


async def diff_run(  # noqa: PLR0913 - explicit diff options
    lock_a: Path,
    lock_b: Path,
    *,
    records: bool = False,
    environ: Mapping[str, str],
    run_options: RunOptions | None = None,
    notice: Notice | None = None,
) -> DiffReport:
    """Compare two lockfiles, optionally at the record level via the local store.

    Args:
        lock_a: Path to the baseline (old) lockfile.
        lock_b: Path to the target (new) lockfile.
        records: When `True`, open the local store read-only, verify both
            record-set tables for each shared record set, and compute exact
            added, removed, changed, and license-changed record `_id` lists.
        environ: Process environment supplying settings and store location.
        run_options: Optional store open overrides for tests.
        notice: Optional callback receiving store waiting notices.

    Returns:
        The `DiffReport`.

    Raises:
        UsageError: If `records` is not a `bool`.
        InputFileRefusedError: If either lockfile cannot be read safely.
        VerifyAbsentError: If `records=True` and the store or a required table
            is missing.
        IntegrityError: If a stored table fails cryptographic verification.
        StoreError: If the store cannot be read.
    """
    if type(records) is not bool:
        msg = "records must be a bool"
        raise UsageError(msg)

    with user_input():
        bytes_a = await read_lock_file(lock_a)
        bytes_b = await read_lock_file(lock_b)
        parsed_a = await to_thread.run_sync(lambda: read_lock(bytes_a))
        parsed_b = await to_thread.run_sync(lambda: read_lock(bytes_b))

    summary_a = _snapshot_summary(parsed_a)
    summary_b = _snapshot_summary(parsed_b)
    notices: list[str] = []

    indexes: dict[str, tuple[list[IndexRow], list[IndexRow]]] | None = None
    if records:
        settings = read_settings(environ)

        def hand_on(text: str) -> None:
            notices.append(text)
            if notice is not None:
                notice(text)

        async with open_read(
            environ,
            platform=sys.platform,
            home=resolve_home_if_needed(environ, platform=sys.platform),
            access=Access(user=os.geteuid(), shared=settings.store_shared),
            clock=SystemClock(),
            notice=hand_on,
            options=run_options,
        ) as store:
            if store.files is None:
                msg = (
                    f"no store lies at {store.location}, so record-level diff"
                    " cannot read tables"
                )
                raise VerifyAbsentError(msg)
            indexes = await _load_common_indexes(summary_a, summary_b, store)

    compared = await to_thread.run_sync(
        lambda: diff_snapshots(summary_a, summary_b, indexes=indexes)
    )
    changed: list[RecordSetDiffReport] = []
    unchanged: list[RecordSetDiffReport] = []
    for item in compared.record_sets:
        entry = RecordSetDiffReport(
            name=item.name,
            change=item.change,
            records_a=item.old.records,
            records_b=item.new.records,
            root_changed=item.old.root_sha256 != item.new.root_sha256,
            license_root_changed=(
                item.old.license_root_sha256 != item.new.license_root_sha256
            ),
            schema_changed=item.old.schema_sha256 != item.new.schema_sha256,
            added=() if item.records is None else item.records.added,
            removed=() if item.records is None else item.records.removed,
            changed=() if item.records is None else item.records.changed,
            license_changed=() if item.records is None else item.records.relicensed,
            records_compared=item.records is not None,
        )
        if item.change is RecordSetChange.EQUAL:
            unchanged.append(entry)
        else:
            changed.append(entry)

    return DiffReport(
        change=compared.change,
        snapshot_id_a=compared.old_snapshot_id,
        snapshot_id_b=compared.new_snapshot_id,
        licensing_id_a=compared.old_licensing_id,
        licensing_id_b=compared.new_licensing_id,
        added_record_sets=compared.added,
        removed_record_sets=compared.removed,
        changed_record_sets=tuple(changed),
        unchanged_record_sets=tuple(unchanged),
        notices=tuple(notices),
    )


def _snapshot_summary(lock: Lock) -> SnapshotSummary:
    record_sets = {
        entry.name: RecordSetSummary(
            schema_sha256=entry.schema_sha256,
            root_sha256=entry.root_sha256,
            license_root_sha256=licensed.license_root_sha256,
            records=entry.records,
        )
        for entry, licensed in zip(
            lock.content.record_sets, lock.licensing.record_sets, strict=True
        )
    }
    return SnapshotSummary(
        snapshot_id=lock.snapshot_id,
        licensing_id=lock.licensing_id,
        record_sets=record_sets,
    )


async def _load_common_indexes(
    summary_a: SnapshotSummary,
    summary_b: SnapshotSummary,
    store: ReadStore,
) -> dict[str, tuple[list[IndexRow], list[IndexRow]]]:
    if store.files is None:  # pragma: no cover - checked by caller
        msg = "store files must be open to read indexes"
        raise InternalError(msg)
    tables = ParquetTableStore(store.files)
    common = sorted(summary_a.record_sets.keys() & summary_b.record_sets.keys())
    loaded_cache: dict[str, list[IndexRow]] = {}
    indexes: dict[str, tuple[list[IndexRow], list[IndexRow]]] = {}
    for name in common:
        rs_a = summary_a.record_sets[name]
        rs_b = summary_b.record_sets[name]
        rows_a = await _read_index_rows(
            tables, store.location, name, rs_a, loaded_cache
        )
        rows_b = await _read_index_rows(
            tables, store.location, name, rs_b, loaded_cache
        )
        indexes[name] = (rows_a, rows_b)
    return indexes


async def _read_index_rows(
    tables: ParquetTableStore,
    location: Path,
    name: str,
    summary: RecordSetSummary,
    cache: dict[str, list[IndexRow]],
) -> list[IndexRow]:
    rs_digest = summary.digest
    cached = cache.get(rs_digest)
    if cached is not None:
        return cached
    expected = TableRecord(
        digest=rs_digest,
        name=name,
        records=summary.records,
        schema_sha256=summary.schema_sha256,
        root_sha256=summary.root_sha256,
        license_root_sha256=summary.license_root_sha256,
    )
    table = await tables.load_table(rs_digest, expected=expected, verify=True)
    if table is None:
        msg = (
            f"the store at {location} lacks the table of {name} ({rs_digest}),"
            " so record-level diff cannot proceed"
        )
        raise VerifyAbsentError(msg)
    rows: list[IndexRow] = list(
        zip(
            table.column("_id").to_pylist(),
            table.column("_record_sha256").to_pylist(),
            table.column("_license").to_pylist(),
            strict=True,
        )
    )
    cache[rs_digest] = rows
    return rows
