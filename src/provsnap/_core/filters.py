# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The source filter: one shape that keeps or drops records by their contributor.

Implements the source filter of "Options of the Built-in Sources" in the lock
specification (`docs/spec/lock-v1.md`). A filter has two members, `exclude`
and `include`, of which at most one is not null; a record passes when
`include` is null or holds the record's value, and `exclude` is null or does
not hold it. A record with no value passes a filter that excludes and fails
one that includes. The filter stands on a heading entry and on the
bioactivity part of a `pubchem` selection, whose values are DSNs, and on a
query of a `chembl` selection, whose values are `src_id` numbers in decimal.
ADR 0059, One Source Filter for Every Source, gives the reasons for the
shape and for its keys, and ADR 0058, A PubChem Selection in Two Parts, those
for the `pubchem` filters.
"""

from typing import Annotated, Self

from pydantic import Field, model_validator

from provsnap._core.model import (
    Model,
    NonEmptyArray,
    NonEmptyText,
    ascending,
    at_most_max,
    rule_error,
)

SRC_ID_PATTERN = "^(0|[1-9][0-9]{0,15})$"
"""The canonical form of a ChEMBL `src_id` in a lock: decimal, no leading zero."""


SrcId = Annotated[str, Field(pattern=SRC_ID_PATTERN), at_most_max("src_id")]
"""A ChEMBL `src_id` in canonical form."""


class SourceFilter(Model):
    """A source filter, as a lock records it.

    Attributes:
        exclude: The values whose records are dropped, sorted, or `None`.
        include: The values whose records are kept, sorted, or `None`.
    """

    exclude: Annotated[NonEmptyArray[NonEmptyText], ascending()] | None
    include: Annotated[NonEmptyArray[NonEmptyText], ascending()] | None

    @model_validator(mode="after")
    def _one_list_at_most(self) -> Self:
        if self.exclude is not None and self.include is not None:
            msg = "at most one of exclude and include is not null"
            raise rule_error(msg)
        return self

    def filters(self) -> bool:
        """Tell whether the filter has a list.

        Returns:
            Whether `exclude` or `include` is not null.
        """
        return self.exclude is not None or self.include is not None

    def passes(self, value: str | None) -> bool:
        """Tell whether a record with a value passes the filter.

        Values are compared as bytes, and never case-folded.

        Args:
            value: The record's value, or `None` when upstream gives it none,
                which no list holds.

        Returns:
            Whether `include` is null or holds the value, and `exclude` is
            null or does not hold it.
        """
        return (self.include is None or value in self.include) and (
            self.exclude is None or value not in self.exclude
        )


class SrcIdFilter(SourceFilter):
    """The source filter of a `chembl` query, whose values are `src_id` numbers.

    Attributes:
        exclude: The `src_id` values whose rows are dropped, sorted in byte
            order, or `None`.
        include: The `src_id` values whose rows are kept, sorted in byte
            order, or `None`.
    """

    exclude: Annotated[NonEmptyArray[SrcId], ascending()] | None
    include: Annotated[NonEmptyArray[SrcId], ascending()] | None


NO_FILTER = SourceFilter(exclude=None, include=None)
"""The filter that a recipe states when it states none: every record passes."""
