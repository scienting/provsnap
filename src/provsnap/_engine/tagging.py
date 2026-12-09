# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""License tagging: each record's `_license` and `_license_rule` (ADR 0030).

The run reads the bytes of the registry that provsnap ships and hands them
to `LicenseTagger`, which loads them once with the core's `read_registry`.
A registry that fails to load is a defect in what provsnap ships, so its
error carries the origin `provsnap` and exits 1 (ADR 0013). The tagger
keeps the reference that "`licensing`" in the lock specification records
for the registry: its version and the SHA-256 of these very bytes.

Each record has one key, `{}`, since no record set that M3a runs has a key
column. So a record's license is the license of its record set's one rule.
It is `LicenseRef-provsnap-unverified` when the registry has no rule for
the record set, as for every plugin's record set (ADR 0031). A registry
that gives a run's record set key columns is a defect in what provsnap
ships, exit 1, since no record carries them yet.

`tag` adds the two assigned columns to a batch of a record set's records,
and only it writes them, so a batch that already holds either is refused:

- `_license`, a string, not null: the assignment's license;
- `_license_rule`, a list of strings, not null: the IDs of the rules that
  matched, sorted, and empty when none did.

It counts the records of each record set by license, the counts of the
record set's licensing entry, which sum to its records, with none for an
empty record set. `verdict` is the verdict of every license that a record
of the run carries, in the one mode of lock version 1.
"""

from collections import Counter
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

import pyarrow as pa

from provsnap._core.canonical import misuse
from provsnap._core.errors import InternalError, InvalidRegistryError, Origin
from provsnap._core.licensing import (
    ASSIGNED_COLUMNS,
    Assignment,
    LicenseCounts,
    LicenseVerdict,
    Mode,
    Registry,
    RegistryReference,
    assign_license,
    compute_verdict,
    read_registry,
)

__all__ = [
    "LICENSE_COLUMN",
    "LICENSE_RULE_COLUMN",
    "LICENSE_RULE_TYPE",
    "LICENSE_TYPE",
    "LicenseTagger",
]

LICENSE_COLUMN: Final = "_license"
"""The column of each record's license."""

LICENSE_RULE_COLUMN: Final = "_license_rule"
"""The column of the rules behind each record's license."""

LICENSE_TYPE: Final = pa.string()
"""The Arrow type of `_license`, which is never null."""

LICENSE_RULE_TYPE: Final = pa.list_(pa.string())
"""The Arrow type of `_license_rule`, which is never null."""

_KEY: Final[Mapping[str, object]] = MappingProxyType({})


class LicenseTagger:
    """The license of each record of a run, by the registry that provsnap ships."""

    def __init__(self, data: bytes) -> None:
        """Load the registry.

        Args:
            data: The bytes of the registry file.

        Raises:
            InvalidRegistryError: If the registry fails to load, carrying the
                origin `provsnap`, so that it exits 1.
        """
        try:
            registry, reference = read_registry(data)
        except InvalidRegistryError as error:
            error.attach_origin(Origin.DECLARATION)
            raise
        self._registry = registry
        self._reference = reference
        self._assignments: dict[str, Assignment] = {}
        self._key_assignments: dict[tuple[str, tuple[str | None, ...]], Assignment] = {}
        self._counts: dict[str, Counter[str]] = {}

    @property
    def registry(self) -> Registry:
        """The registry."""
        return self._registry

    @property
    def reference(self) -> RegistryReference:
        """The registry's version and the digest of its bytes, for the lock."""
        return self._reference

    def _rule_record_set(self, record_set: str) -> str:
        if (
            record_set not in self._registry.columns
            and record_set.startswith("chembl.")
            and "chembl.query" in self._registry.columns
        ):
            return "chembl.query"
        return record_set

    def assignment(self, record_set: str) -> Assignment:
        """Return the license of every record of a record set, and its rules.

        Args:
            record_set: The record set's full name.

        Returns:
            The assignment of the record set's one key, `{}`.

        Raises:
            InternalError: If the registry gives the record set key columns.
        """
        if type(record_set) is not str:
            raise misuse(record_set, "a record-set name as a string")
        rule_rs = self._rule_record_set(record_set)
        found = self._assignments.get(rule_rs)
        if found is None:
            if self._registry.columns.get(rule_rs, ()) != ():
                msg = (
                    f"the registry gives the record set {record_set} key columns,"
                    " which no record of a run carries"
                )
                raise InternalError(msg)
            found = assign_license(self._registry, rule_rs, [_KEY])
            self._assignments[rule_rs] = found
        return found

    def tag(self, record_set: str, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Add `_license` and `_license_rule` to a batch of a record set's records.

        Args:
            record_set: The record set's full name.
            batch: Records of the record set, without the two columns.

        Returns:
            The batch with the two columns added after its own, and the
            records counted by their license.

        Raises:
            InternalError: If the batch is not a record batch or already holds
                either column, or the registry gives the record set key
                columns.
        """
        if not isinstance(batch, pa.RecordBatch):
            raise misuse(batch, "a pyarrow RecordBatch")
        held = sorted(ASSIGNED_COLUMNS & set(batch.schema.names))
        if held:
            msg = (
                f"a batch of the record set {record_set} already holds"
                f" {', '.join(held)}, which only the tagging step writes"
            )
            raise InternalError(msg)
        rule_rs = self._rule_record_set(record_set)
        key_cols = self._registry.columns.get(rule_rs, ())
        rows = batch.num_rows
        counts = self._counts.setdefault(record_set, Counter())
        if not key_cols:
            assigned = self.assignment(record_set)
            licenses = _repeat(assigned.license, LICENSE_TYPE, rows)
            rules = _repeat(list(assigned.rules), LICENSE_RULE_TYPE, rows)
            if rows:
                counts[assigned.license] += rows
        else:
            missing_cols = [col for col in key_cols if col not in batch.schema.names]
            if missing_cols:
                msg = (
                    f"the registry gives the record set {record_set} key columns,"
                    " which no record of a run carries"
                )
                raise InternalError(msg)
            licenses, rules = self._tag_keyed(rule_rs, key_cols, batch, counts)
        return batch.append_column(
            pa.field(LICENSE_COLUMN, LICENSE_TYPE, nullable=False), licenses
        ).append_column(
            pa.field(LICENSE_RULE_COLUMN, LICENSE_RULE_TYPE, nullable=False), rules
        )

    def _tag_keyed(
        self,
        record_set: str,
        key_cols: tuple[str, ...],
        batch: pa.RecordBatch,
        counts: Counter[str],
    ) -> tuple[pa.Array, pa.Array]:
        columns = [batch.column(col).to_pylist() for col in key_cols]
        license_values: list[str] = []
        rule_values: list[list[str]] = []
        for row_index in range(batch.num_rows):
            key_tuple = tuple(col_vals[row_index] for col_vals in columns)
            cache_key = (record_set, key_tuple)
            assigned = self._key_assignments.get(cache_key)
            if assigned is None:
                key_map = dict(zip(key_cols, key_tuple, strict=True))
                assigned = assign_license(self._registry, record_set, [key_map])
                self._key_assignments[cache_key] = assigned
            license_values.append(assigned.license)
            rule_values.append(list(assigned.rules))
            counts[assigned.license] += 1
        return (
            pa.array(license_values, type=LICENSE_TYPE),
            pa.array(rule_values, type=LICENSE_RULE_TYPE),
        )

    def counts(self, record_set: str) -> LicenseCounts:
        """Return the records of a record set that `tag` saw, by license.

        Args:
            record_set: The record set's full name.

        Returns:
            Each license and its number of records, each at least 1: empty for
            a record set with no record.
        """
        return LicenseCounts(self._counts.get(record_set, Counter()))

    def verdict(self) -> LicenseVerdict:
        """Return the verdict of every license that a record of the run carries.

        Returns:
            The verdict in the one mode of lock version 1, redistribution.
        """
        licenses = sorted({name for counts in self._counts.values() for name in counts})
        return compute_verdict(licenses, self._registry, mode=Mode.REDISTRIBUTION)


def _repeat(value: object, arrow_type: pa.DataType, rows: int) -> pa.Array:
    # One value in every row; `pa.repeat` needs a row at least.
    if rows == 0:
        return pa.array([], type=arrow_type)
    return pa.repeat(pa.scalar(value, type=arrow_type), rows)
